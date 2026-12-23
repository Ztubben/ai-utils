"""Give a red deferred check back to the Implementation Agent (#217).

A gating step with ``runs: github`` is judged by its check on GitHub alone.
When that check fails on the current head of a Story In Review, the agent gets
the failing check and the tail of its log once, and its commits are published
as a new head for CI to judge again.

A red head is an iteration that did not reach green, so it spends one Attempt.
The comment that records the Attempt also says which head it was for, and it is
posted before the launch: neither a crash nor another Slot can charge the same
head twice or launch a second repair for it.
"""
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_handoff  # noqa: E402
import ralph_ledger  # noqa: E402
import ralph_review_complete  # noqa: E402
import ralph_review_context  # noqa: E402
import ralph_review_render  # noqa: E402
import ralph_review_respond  # noqa: E402
import ralph_review_round  # noqa: E402
import ralph_review_update  # noqa: E402
import ralph_usage  # noqa: E402

TEXT = ralph_review_context.TEXT

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPAIR_PROMPT = os.path.join(REPO_ROOT, "prompts", "repair.v1.md")

# What `repair` returns when the Story can go no further on its own. Not exit
# codes: the window turns them into its own endings.
PARKED = ralph_review_update.PARKED
BLOCKED = "blocked"

EXIT_RETRY = ralph_review_update.EXIT_RETRY

# This head's red checks were charged as an Attempt and are being repaired.
RED_HEAD_TEMPLATE = "<!-- ralph-red-head:v1 head=%s -->"
# The provider never finished that repair, so it may be launched again. The
# Attempt stands.
VOID_TEMPLATE = "<!-- ralph-repair-void:v1 head=%s -->"

# How much log the prompt carries, over all red checks together.
MAX_LOG = 20000

# A GitHub Actions job, as the check's link names it.
_JOB = re.compile(r"/actions/runs/\d+/job/(\d+)(?:[/?#]|$)")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+Z ?",
                        re.MULTILINE)


def _marked(comments, marker):
    return any(marker in ralph_handoff._comment_body(comment)
               for comment in comments or [])


def recorded(comments, head):
    """Was *head* already charged as a red head?"""
    return _marked(comments, RED_HEAD_TEMPLATE % head)


def voided(comments, head):
    """Did the provider fail the repair of *head*, so that it is still owed?"""
    return _marked(comments, VOID_TEMPLATE % head)


def link_of(entry):
    """Where a person reads this check, or None."""
    return entry.get("detailsUrl") or entry.get("targetUrl") or None


def log_tail(text, limit=MAX_LOG):
    """The end of a job's log, without timestamps and colours."""
    text = _TIMESTAMP.sub("", _ANSI.sub("", text)).replace("\r", "").strip()
    if len(text) <= limit:
        return text
    return "[earlier output left out]\n" + text[-limit:]


def fetch_log(entry, root, limit=MAX_LOG):
    """``(tail, None)`` of the log behind a check, or ``(None, why not)``."""
    job = _JOB.search(link_of(entry) or "")
    if not job:
        return None, "the check does not link to a GitHub Actions job"
    try:
        proc = subprocess.run(
            ["gh", "api", "repos/{owner}/{repo}/actions/jobs/%s/logs"
             % job.group(1)], cwd=root, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, **TEXT)
    except OSError as exc:
        return None, str(exc)
    if proc.returncode:
        return None, proc.stderr.strip() or "gh api exited %d" % proc.returncode
    tail = log_tail(proc.stdout, limit)
    return (tail, None) if tail else (None, "the log is empty")


def describe(entries, logs):
    """The failing checks as Markdown: name, result, link and log tail."""
    parts = []
    for entry, (tail, error) in zip(entries, logs):
        parts += [
            "### `%s`" % ralph_review_complete.check_name(entry), "",
            "- Result: %s" % (entry.get("conclusion") or entry.get("state")),
            "- Link: %s" % (link_of(entry) or "(the check has none)"), "",
            "The end of its log:\n\n%s" % ralph_review_context.fenced(tail)
            if tail else "Its log is unavailable: %s" % error, ""]
    return "\n".join(parts).rstrip()


def repair_prompt(story, pull_request, checks, prompt_path=REPAIR_PROMPT):
    """The instructions, then the failing checks and the Story."""
    with open(prompt_path, **TEXT) as fh:
        instructions = fh.read().rstrip()
    return "\n".join([
        instructions, "", "---", "",
        "Story: #%s — %s" % (story["number"], story.get("title", "")),
        "Pull request: #%s" % pull_request.get("number", "?"),
        "Branch: %s" % pull_request["headRefName"],
        "Exact head commit: %s" % pull_request["headRefOid"],
        "", "## Failing checks", "", checks,
        "", "## The Story", "", (story.get("body") or "").strip(), ""])


def attempt_reason(head, entries):
    """What the Attempt's comment says, with the head it was spent on."""
    return "%s on pull-request head %s.\n\n%s" % (
        "; ".join("the check `%s` failed on GitHub%s"
                  % (ralph_review_complete.check_name(entry),
                     " (%s)" % link_of(entry) if link_of(entry) else "")
                  for entry in entries),
        head, RED_HEAD_TEMPLATE % head)


def park_need(pull_request, entries, tried):
    """What a person must do about a red head that Ralph did not repair."""
    return (
        "The full gate is red on GitHub for pull request #%s at %s, and Ralph "
        "has no repair for it:\n\n%s\n\n%s\n\n"
        "Fix it and push `%s` (without rewriting its history), or run the "
        "check again if the code is not at fault."
        % (pull_request.get("number", "?"), pull_request["headRefOid"],
           "\n".join("- `%s`: %s" % (ralph_review_complete.check_name(entry),
                                      link_of(entry) or "(no link)")
                     for entry in entries),
           tried, pull_request["headRefName"]))


class _Repair:
    """One red head, and the steps that may follow from it."""

    def __init__(self, story, pull_request, config, root, entries):
        self.story = story
        self.number = story["number"]
        self.pull_request = pull_request
        self.config = config
        self.root = root
        self.entries = entries
        self.head = pull_request["headRefOid"]
        self.checkout = ralph_review_respond.Checkout(
            root, pull_request.get("headRefName"))

    def fence(self):
        ralph_claim.fence_mutation(self.number, self.root,
                                   self.config["concurrency"]["claim_ttl"])

    def run(self, commands, what):
        run = ralph_review_render.run_plan(commands, cwd=self.root)
        if not run.ok:
            sys.stderr.write("FAILED: %s of #%s (exit %d): %s\n" % (
                what, self.number, run.failed.returncode,
                run.failed.output.strip()))
        return run.ok

    def moved(self):
        """Is the pull request's branch past this head on origin?"""
        tip, = ralph_review_context.branch_tips(self.root, self.checkout.branch)
        return tip != self.head

    def local(self):
        """The local Story ref's commit; this head when there is no such ref."""
        try:
            return self.checkout.head()
        except RuntimeError:
            return self.head

    def grown(self, new):
        return new != self.head and self.checkout.is_ancestor(self.head, new)

    def park(self, tried):
        self.fence()
        plan = ralph_failure.park_plan(
            self.story, park_need(self.pull_request, self.entries, tried),
            (self.config.get("notify") or {}).get("github"))
        return PARKED if self.run(plan.commands, "parking") else 1

    def publish(self, new):
        self.fence()
        # Never forced: a head that moved meanwhile refuses it, and the next
        # poll starts from that one. A failed push is tried again by the next
        # poll, which finds these commits and launches nobody.
        if not self.run([self.checkout.push_command(new)], "repair push"):
            return EXIT_RETRY
        print("OK: pushed a repair of #%s's red head %s; CI judges %s next"
              % (self.number, self.head[:12], new[:12]))
        return 0

    def charge(self):
        """Spend this head's Attempt; None to go on, or what `repair` returns."""
        self.fence()
        ok, blocked = ralph_failure.record_attempt(
            self.number, attempt_reason(self.head, self.entries),
            self.config["limits"]["max_attempts"], cwd=self.root)
        if not ok:
            sys.stderr.write("ralph: could not record the Attempt of #%s's red "
                             "head\n" % self.number)
            return 1
        return BLOCKED if blocked else None

    def void(self):
        self.fence()
        self.run([["gh", "issue", "comment", str(self.number), "--body",
                   "%s\n\nThe Implementation Agent did not finish the repair of "
                   "%s, so it may be launched again for it. The Attempt already "
                   "recorded for this head stands."
                   % (VOID_TEMPLATE % self.head, self.head)]], "repair void")

    def launch(self, comments):
        """Run the agent: ``(Outcome or None, errors)``."""
        share = MAX_LOG // len(self.entries)
        checks = describe(self.entries, [fetch_log(entry, self.root, share)
                                         for entry in self.entries])
        outcome, errors = ralph_agent.launch_role(
            self.config, "implementation",
            repair_prompt(self.story, self.pull_request, checks),
            story=self.story, no_publish=self.root)
        if outcome is not None:
            event = ralph_usage.invocation_event(
                outcome.usage, role="implementation", phase=ralph_usage.REPAIR,
                model=outcome.model, provider=outcome.provider,
                story=self.number, pull_request=self.pull_request.get("number"),
                head=self.head)
            ralph_usage.emit(event)
            ralph_ledger.record(self.number, event, cwd=self.root,
                                comments=comments)
        return outcome, errors


def repair(story, pull_request, config, root, entries):
    """Repair the red checks *entries* of this head once.

    Returns 0 when the next poll should look again, `BLOCKED` when the head
    spent the Story's last Attempt, `PARKED` when the one repair produced
    nothing to publish, `EXIT_RETRY` when origin or GitHub did not answer, the
    provider's own code when it did not finish, and 1 or 2 for a failure the
    next Tick may retry. `ClaimLost` is not caught: it ends the window.
    """
    job = _Repair(story, pull_request, config, root, entries)
    try:
        # Read fresh and never assumed empty: a blip here would charge a head
        # twice.
        comments = ralph_review_round.story_comments(job.number, root)
        if job.moved():
            print("OK: #%s's head moved past %s; looking again"
                  % (job.number, job.head[:12]))
            return 0
        void = voided(comments, job.head)
        spent = recorded(comments, job.head)
        if spent and not void:
            new = job.local()
            if job.grown(new):
                return job.publish(new)
            return job.park("The Implementation Agent already had its one try "
                            "at this head, and there is no new commit.")
        job.checkout.checkout_story_branch()
    except ralph_claim.ClaimLost:
        raise
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not prepare the repair of #%s: %s\n"
                         % (job.number, exc))
        return EXIT_RETRY

    if not spent:
        ended = job.charge()
        if ended is not None:
            return ended

    outcome, errors = job.launch(comments)
    if outcome is None or outcome.kind != ralph_agent.NORMAL:
        # An outage or a session limit is no answer about the code.
        if not void:
            job.void()
        if outcome is not None:
            errors = ralph_agent.failure_report("implementation agent", outcome)
        sys.stderr.write("REFUSED: repair of #%s\n" % job.number)
        for error in errors:
            sys.stderr.write("  - %s\n" % error)
        return (2 if outcome is None else
                ralph_review_respond.EXIT_CODES.get(outcome.kind, 2))

    new = job.local()
    if job.grown(new):
        return job.publish(new)
    try:
        if job.moved():
            print("OK: #%s's head moved during its repair; looking again"
                  % job.number)
            return 0
    except (OSError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not read #%s's head: %s\n"
                         % (job.number, exc))
        return EXIT_RETRY
    why = ("made no new commit" if new == job.head else
           "rewrote the branch's history, which Ralph never publishes")
    words = (outcome.output or "").strip()[-2000:]
    return job.park("The Implementation Agent got its one try at this head and "
                    "%s.%s" % (why, " Its last words:\n\n%s"
                               % ralph_review_update.quoted([words])
                               if words else ""))
