"""Bounded in-tick waiting for model review (#54).

The orchestration process owns waiting, not either model: the tick holds its
lock, polls durable GitHub state with backoff, and launches an agent only when
there is work to do.  Idle GitHub time therefore costs no tokens at all.
"""
import json
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_config  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_complete  # noqa: E402
import ralph_review_deadlock  # noqa: E402
import ralph_review_human  # noqa: E402
import ralph_review_repair  # noqa: E402
import ralph_review_respond  # noqa: E402
import ralph_review_round  # noqa: E402
import ralph_review_update  # noqa: E402

# What the tick may do about this pull request right now.
REVIEW = "review"      # the head has no review yet: launch a Negotiation Round
RESPOND = "respond"    # the review requested changes: answer it with a fix round
REPAIR = "repair"      # a check finished red on this head: launch a fix for it
ESCALATE = "escalate"  # the rounds are spent and it is still unsettled: ask a human
ARBITRATE = "arbitrate"  # a human decided; act on it before anything else
COMPLETE = "complete"  # both halves of the gate are satisfied: finish the Story
UPDATE = "update"      # the head lacks its current base: merge the base into it
FINISH = "finish"      # already merged, Story still open: close it, merge nothing
HOLD = "hold"          # ready but for a protected control-plane path: ask a human
HELD = "held"          # that human was asked at this head: end the wait
WAIT = "wait"          # nothing Ralph can act on; keep polling, spend nothing
GONE = "gone"          # no marked pull request, or it is no longer open

# How the wait itself ended (REVIEW is never an ending; it is a step).
EXPIRED = "expired"    # the bounded window closed: Handoff and end the tick
FAILED = "failed"      # a step did not complete; leave it for the next tick
BLOCKED = "blocked"    # a model kept producing nothing usable: Attempts ran out
STOPPED = "stopped"    # the tick was interrupted and asked the wait to end

# The tick reads the ending as an exit code. Window expiry is its own code
# because it is the one ending that obliges the caller to write a Handoff --
# and it is not a failure: the Story is intact and the next tick resumes it.
EXIT_WINDOW_EXPIRED = 14

# Deadlock is its own ending too, and also not a failure: one Story stopped,
# the loop did not. The caller may go straight on to the next Story rather than
# writing a Handoff for one that is now blocked.
EXIT_ESCALATED = 15

# And so is completion: the Story is finished, so the tick is free to go
# straight on to the next one rather than ending on it.
EXIT_COMPLETED = 16

# A model that produced nothing usable spends an Attempt each time, and so does
# every head whose CI finished red (#228); when that blocks the Story it is one
# Story's ending, like a deadlock (#95).
EXIT_BLOCKED = 19

# Only a person's Approve is missing. A person answers in hours or days, so no
# window is spent on it: the Story stays In Review and the caller goes on to
# other work (#195). (17, 18, 20 and 21 are other modules' codes.)
EXIT_HELD = 22

# Only a person can go on: the base conflicts with the Story (#168) and the
# Implementation Agent's one try at it is spent (#219), or a red check's repair
# published no fix (#228). The Story is parked on needs-human; parking spends no
# Attempt and the breaker is not asked.
EXIT_PARKED = 23


class Parked(Exception):
    """A step parked the Story on a human: the window ends, nothing failed.

    The message says why, as the end of a sentence about the Story.
    """


class Blocked(Exception):
    """A step spent the Story's last Attempt itself. The message says on what."""


# However long the window is, a poll never falls further apart than this: the
# backoff is there to stop hammering the API, not to sleep through the arrival
# of the thing being waited for.
MAX_POLL_SECONDS = 300

# How often a sleeping wait looks up to see whether it was asked to stop.
STOP_POLL_SECONDS = 0.2


# A step can fail because the negotiation went wrong, or because the provider
# did.  Only the first is this tick's answer: a provider outage, a quota or
# authentication refusal, and output the wrapper would not publish all leave the
# pull request exactly as it was -- no review posted, so no Negotiation Round
# spent -- and the next poll may well find the outage over.  So they are retried
# inside the window rather than ending it (#61).
RETRYABLE_EXITS = (ralph_agent.EXIT_INFRASTRUCTURE_FAILURE,
                   ralph_review_round.EXIT_INVALID_OUTPUT)


def step_outcome(rc, what):
    """The ``(ok, errors, retryable)`` verdict on one step's exit code."""
    if rc == 0:
        return True, [], False
    return False, ["%s exited %d" % (what, rc)], rc in RETRYABLE_EXITS


class WaitResult:
    """How the wait ended, and what it cost."""

    def __init__(self, kind, errors=None, polls=0, invocations=0, elapsed=0,
                 retries=0):
        self.kind = kind
        self.errors = errors or []
        self.polls = polls
        self.invocations = invocations
        self.elapsed = elapsed
        # Provider failures ridden out inside the window. They cost invocations
        # but no Negotiation Round, so the two are counted separately.
        self.retries = retries


def next_step(pull_request, comments=None, max_rounds=None, protected=(),
              approvers=(), required=None, behind=lambda: False,
              deferred=()):
    """The one decision a poll makes, from durable state only.

    `comments` are the Story's, where Ralph records each round's review result
    and each response to one.  `max_rounds` bounds the negotiation: once the
    budget is spent and the two models still owe each other a move, the
    disagreement is a human's to settle, not a third model's.  `approvers` are
    the handles whose approval marker counts, for the deployments where GitHub's
    native controls are closed to the only human in the loop.  `required` names
    the checks the head must carry, one per gating step.  `behind` says whether
    the head lacks its base's current tip; it asks origin, so it is a callable
    and only a Story about to complete, or one that conflicts, pays for it.  A
    pull request that conflicts goes straight to `UPDATE`: GitHub runs no CI on
    it, so it would never become ready by waiting.  `deferred` names the gating
    steps that run on GitHub (#216): a round owed to a head is held back until
    each one's check has succeeded there, while an answer, an escalation or a
    human's decision waits for nothing.  Anything Ralph
    cannot act on is ``WAIT``, which costs nothing at all -- no context, no
    invocation.
    """
    if not ralph_review.is_managed_pr(pull_request):
        return GONE
    state = (pull_request.get("state") or "OPEN").upper()
    if state == "MERGED":
        # A completion cut short after its merge, or a human's merge: either
        # way the code has landed, and all that is left is the Story itself.
        return FINISH
    if state != "OPEN":
        return GONE
    head = pull_request.get("headRefOid")
    # A human's decision outranks everything the two models owe each other, so
    # it is read first -- and it is read from GitHub's own review controls,
    # which is the whole point: there are no commands to learn. Where those
    # controls are closed to the only human in the loop, a marker from a
    # configured approver stands in for them, and for nothing else.
    decision = ralph_review_human.human_decision(pull_request, approvers)
    if decision is not None and not ralph_review.arbitrated(comments, decision.id):
        return ARBITRATE
    if pull_request.get("mergeable") == "CONFLICTING" and behind():
        return UPDATE
    gate = ralph_review_complete.gate_for(pull_request, comments,
                                          protected=protected,
                                          required=required)
    if gate.ok:
        # Both halves hold at this exact commit: CI is green and the review
        # context is satisfied -- by an approving review, or by a human's
        # Approve, which open model findings never reopen. But what merges must
        # have been tested against the base it lands on.
        return UPDATE if behind() else COMPLETE
    if gate.held_for_human:
        # Everything a model can settle is settled, and the change touches the
        # control plane, so the last word is a person's. The notice is posted
        # once per head; after that nothing here is owed by a model or by CI.
        return HELD if ralph_review.control_plane_held(comments, head) else HOLD
    # Reviews and answers alternate, so which side owes a move is simply which
    # of them is behind.  A dispute leaves the head where it was, which is why
    # this counts rounds at the head rather than asking whether the head has
    # ever been reviewed at all.
    owed = None
    if ralph_review.needs_review(pull_request, comments):
        owed = REVIEW
    elif (ralph_review.latest_result(comments, head) or {}).get("verdict") \
            == "request_changes":
        owed = RESPOND
    # A check that finished red stays red however long the window is (#228). Only
    # a requested change goes first: its answer usually moves the head anyway. A
    # review does not, since the repair would leave its verdict on a dead head.
    red = ralph_review_complete.failing_checks(pull_request, required)
    if owed is None:
        return REPAIR if red else WAIT
    # The budget is spent in *rounds*, counted against this **Story**: a review
    # of an amended head and a re-review after a dispute both cost one, because
    # both spend an invocation on the same disagreement.  Counted on the Story
    # rather than on the pull request, so a Story's budget is its own however
    # many Stories preceded it in the same Feature -- and only since the last
    # approving review or human decision, which ended the disagreement the
    # rounds before it were about.
    spent = ralph_review.rounds_disputed(comments)
    review = WAIT if ralph_review_complete.deferred_errors(
        pull_request, deferred) else REVIEW
    if max_rounds is not None and spent >= max_rounds:
        # A resolved conflict is code nobody reviewed, not one more turn of the
        # old disagreement (#219): it gets its round even when the budget is
        # spent. It gets it before a repair too, because the repaired head would
        # no longer be the resolution and would escalate unreviewed. Only a red
        # deferred check goes first: that review could never start.
        if owed == REVIEW and ralph_review.owed_resolution_review(pull_request,
                                                                  comments):
            return REPAIR if any(name in deferred for name, _, _ in red) else review
        return ESCALATE
    if owed == REVIEW:
        return REPAIR if red else review
    return owed


class WaitPolicy:
    """How long to wait for review, how often to look, and for how many rounds."""

    def __init__(self, window_seconds, first_poll, max_poll=MAX_POLL_SECONDS,
                 max_rounds=None):
        self.window_seconds = window_seconds
        self.first_poll = first_poll
        self.max_poll = max_poll
        self.max_rounds = max_rounds

    @classmethod
    def from_config(cls, config):
        """The target repository's window, in the units it configures it in."""
        review = (config or {}).get("review") or {}
        return cls(window_seconds=review["wait_minutes"] * 60,
                   first_poll=review["poll_seconds"],
                   max_rounds=review["max_rounds"])

    def expired(self, elapsed):
        return elapsed >= self.window_seconds

    def sleep_for(self, poll_index, elapsed):
        """How long to sleep before poll number *poll_index* (0-based).

        The window is the bound, so the final sleep is clipped to what is left
        of it rather than overrunning it -- a wait that ends late would hold the
        tick's lock past the point where a Handoff was due.
        """
        remaining = self.window_seconds - elapsed
        if remaining <= 0:
            return 0
        return min(self.first_poll * (2 ** poll_index), self.max_poll, remaining)


def await_review(policy, fetch, act, sleep, now, read_comments=None,
                 read_protected=None, approvers=(), required=None,
                 record_attempt=None,
                 stopping=lambda: False, behind=lambda pull_request: False,
                 deferred=()):
    """Poll durable state until the negotiation moves on or the window closes.

    ``fetch`` reads the pull request and ``read_comments`` the Story's recorded
    rounds; ``act`` runs the step those imply and returns ``(ok, errors)``.
    Everything between polls is sleep: waiting spends no context and makes no
    model invocation, which is the point of doing it here rather than inside an
    agent.  One window can carry a whole exchange -- review, answer, review of
    the answered head -- because each step changes the durable state the next
    poll reads.

    ``record_attempt(step, errors)`` is told of every retryable failure and
    returns True when it blocked the Story. Without it a model that keeps
    returning nothing usable is relaunched every poll of every window
    (autopilot_controller #72: 15 empty reviews).

    ``stopping()`` says whether the tick was interrupted. It is asked between
    steps only: a step publishes, labels or merges, and is never cut in half.
    """
    read_comments = read_comments or (lambda: [])
    read_protected = read_protected or (lambda pull_request: ())
    started, polls, invocations, retries = now(), 0, 0, 0
    last_errors = []
    while True:
        pull_request = fetch()
        polls += 1
        step = next_step(pull_request, read_comments(),
                         max_rounds=policy.max_rounds,
                         protected=read_protected(pull_request),
                         approvers=approvers, required=required,
                         behind=lambda: behind(pull_request),
                         deferred=deferred)
        elapsed = now() - started
        if step in (GONE, HELD):
            return WaitResult(step, polls=polls, invocations=invocations,
                              elapsed=elapsed, retries=retries)
        if step in (REVIEW, RESPOND, ESCALATE, ARBITRATE, COMPLETE, FINISH,
                    HOLD, UPDATE, REPAIR):
            # Escalation is Ralph's own bookkeeping -- a comment, a review
            # request, a label -- so it costs no model invocation. Arbitration
            # may or may not launch one, depending on what the human decided.
            if step in (REVIEW, RESPOND, REPAIR):
                invocations += 1
            ok, errors, retryable = act(step, pull_request)
            if stopping() and not ok:
                # Most likely the interrupt itself, which reached the agent
                # too: no verdict on the step, and no Attempt to charge.
                return WaitResult(STOPPED, errors=errors, polls=polls,
                                  invocations=invocations,
                                  elapsed=now() - started, retries=retries)
            if not ok and not retryable:
                # Retrying a step that failed on its own terms every poll would
                # spend an invocation each time; the next tick retries it once.
                return WaitResult(FAILED, errors=errors, polls=polls,
                                  invocations=invocations, elapsed=elapsed,
                                  retries=retries)
            if not ok:
                # The provider failed, not the negotiation: the pull request is
                # untouched, so this is simply a poll that achieved nothing.
                # The backoff between polls is what keeps it from being a storm.
                retries += 1
                last_errors = errors
                if record_attempt is not None and record_attempt(step, errors):
                    return WaitResult(BLOCKED, errors=errors, polls=polls,
                                      invocations=invocations,
                                      elapsed=now() - started, retries=retries)
            elif step in (ESCALATE, COMPLETE, FINISH):
                # Nothing is left to wait for. Either the Story is blocked with
                # a human asked, or it is finished. Sitting out the rest of the
                # window would hold the tick's lock over work that has stopped.
                return WaitResult(step, polls=polls, invocations=invocations,
                                  elapsed=now() - started, retries=retries)
            elif step == HOLD:
                # The notice is up, and only a person can move this on.
                return WaitResult(HELD, polls=polls, invocations=invocations,
                                  elapsed=now() - started, retries=retries)
            elapsed = now() - started
        if stopping():
            return WaitResult(STOPPED, polls=polls, invocations=invocations,
                              elapsed=elapsed, retries=retries)
        if policy.expired(elapsed):
            return WaitResult(EXPIRED, errors=last_errors, polls=polls,
                              invocations=invocations, elapsed=elapsed,
                              retries=retries)
        sleep(policy.sleep_for(polls - 1, elapsed))
        if stopping():
            return WaitResult(STOPPED, polls=polls, invocations=invocations,
                              elapsed=now() - started, retries=retries)


def _load(path):
    if path == "-":
        return json.load(sys.stdin)
    with open(path) as fh:
        return json.load(fh)


def _cmd_await(rest):
    if not 1 <= len(rest) <= 3 or not rest[0]:
        sys.stderr.write("usage: ralph --await-review STORY [CONFIG] [ROOT]\n")
        return 2
    story_path = rest[0]
    config_path = rest[1] if len(rest) > 1 and rest[1] else ".ralph.yml"
    root = os.path.abspath(rest[2] if len(rest) > 2 and rest[2] else os.getcwd())

    validated = ralph_config.load_and_validate(config_path)
    if not validated.ok:
        sys.stderr.write("INVALID CONFIG: %s\n" % config_path)
        for error in validated.errors:
            sys.stderr.write("  - %s\n" % error)
        return 2
    try:
        story = _load(story_path)
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read story: %s\n" % exc)
        return 2

    seen = {"pull_request": None}
    last = {"rc": 0}

    def fetch():
        # Durable state only: whatever this reads, another tick or a human
        # would read the same. Once a pull request is known, a gh blip reads as
        # "nothing new" rather than "it is gone", so an outage cannot end the
        # window early or, worse, look like a resolved negotiation.
        try:
            pull_request, _ = ralph_review_round.discover_pull_request(
                story, cwd=root)
            if pull_request is None:
                # Nothing open. If the Story's pull request was merged, the
                # completion that merged it never closed the Story; finding it
                # here is what lets the Story finish instead of being resumed
                # and reported gone on every tick.
                pull_request = ralph_review_round.discover_merged_pull_request(
                    story, cwd=root)
        except (OSError, ValueError, RuntimeError) as exc:
            sys.stderr.write("ralph: could not read review state: %s\n" % exc)
            return seen["pull_request"]
        seen["pull_request"] = pull_request
        return pull_request

    def read_comments():
        # The Story is where each round's review result and each response are
        # recorded, so this is what tells a poll whether a review is answered.
        try:
            return ralph_review_respond.story_comments(story["number"], root)
        except (OSError, ValueError, RuntimeError) as exc:
            sys.stderr.write("ralph: could not read the Story's rounds: %s\n" % exc)
            return []

    def act(step, pull_request):
        # Fenced per step, not once per window (#139, F-2): the entry fence ran
        # before the first poll, and a window sleeps between polls -- past a
        # lease, if the machine suspends. Every step here writes: a review, a
        # response, an escalation, a label, a merge. `ClaimLost` is not caught:
        # it ends the window at once, through `await_review`, rather than
        # letting the next poll decide another step on a Story that is no
        # longer this Slot's.
        ralph_claim.fence_mutation(story["number"], root,
                                   validated.config["concurrency"]["claim_ttl"])

        def outcome(rc, what):
            # A step refused on the Claim is not a step that failed: the
            # takeover can land *inside* it -- while the agent runs, which the
            # fence above cannot see -- and the inner fences report it with
            # the same code (#139, F-2). Read as an ordinary failure it became
            # exit 1, and the Tick asked the circuit breaker about a Story
            # this Slot no longer owns; raised, it ends the window as the lost
            # Claim it is.
            if rc == ralph_claim.EXIT_CLAIM_LOST:
                raise ralph_claim.ClaimLost(
                    "claim #%s lost during the %s" % (story["number"], what))
            return step_outcome(rc, what)
        if step == HOLD:
            try:
                protected = ralph_review_complete.protected_for(
                    pull_request, validated.config, root)
            except (OSError, ValueError, RuntimeError) as exc:
                return False, ["could not read the reviewed diff: %s" % exc], False
            rc = ralph_review_complete.hold(story, pull_request,
                                            validated.config, root, protected)
            return outcome(rc, "control-plane hold")
        if step == UPDATE:
            # Never charged as an Attempt, not even when a conflict launched the
            # Implementation Agent (#219): its failure parks the Story.
            try:
                ralph_review_update.ensure_branch(pull_request, root)
            except (OSError, RuntimeError) as exc:
                sys.stderr.write("ralph: could not create the local Story "
                                 "branch: %s\n" % exc)
                last["rc"] = ralph_review_update.EXIT_RETRY
                return outcome(last["rc"], "base update")
            rc = last["rc"] = ralph_review_update.update(
                story, pull_request, validated.config, root,
                protected=read_protected(pull_request))
            if rc == ralph_review_update.PARKED:
                raise Parked("conflicts with its base")
            return outcome(rc, "base update")
        if step == COMPLETE:
            rc = ralph_review_complete.complete(story, pull_request,
                                                validated.config, root)
            return outcome(rc, "completion")
        if step == FINISH:
            rc = ralph_review_complete.complete(story, pull_request,
                                                validated.config, root,
                                                already_merged=True)
            return outcome(rc, "completion of a merged pull request")
        if step == ARBITRATE:
            rc = ralph_review_human.arbitrate(story, pull_request,
                                              validated.config, root)
            return outcome(rc, "arbitration")
        if step == ESCALATE:
            rc = ralph_review_deadlock.escalate(story, pull_request,
                                                validated.config, root)
            return outcome(rc, "escalation")
        if step == REPAIR:
            rc = last["rc"] = ralph_review_repair.repair(
                story, pull_request, validated.config, root)
            if rc == ralph_review_repair.PARKED:
                raise Parked("has a red check its repair did not fix")
            if rc == ralph_review_repair.BLOCKED:
                raise Blocked("CI stayed red")
            return outcome(rc, "repair of a red check")
        if step == RESPOND:
            rc = last["rc"] = ralph_review_respond.respond_to_review(
                story, pull_request, validated.config, root)
            return outcome(rc, "response round")
        rc = last["rc"] = ralph_review_round.run_round(story, pull_request,
                                                       validated.config, root)
        return outcome(rc, "review round")

    def record_attempt(step, errors):
        # Only a model that answered with nothing usable spends an Attempt; an
        # infrastructure failure launched nothing billable and stays a free
        # retry within the window (#61).
        if last["rc"] != ralph_review_round.EXIT_INVALID_OUTPUT:
            return False
        # Fenced like the step it accounts for (#139, F-2 of round 2): an
        # answer that does not validate returns before the publish fence, so
        # a takeover inside that invocation is seen here or not at all -- and
        # unseen, it charged the new holder's Story an Attempt. `ClaimLost`
        # ends the window, as it does in `act`.
        ralph_claim.fence_mutation(story["number"], root,
                                   validated.config["concurrency"]["claim_ttl"])
        agent = "Review Agent" if step == REVIEW else "Implementation Agent"
        ok, blocked = ralph_failure.record_attempt(
            story["number"], "the %s produced no usable result (%s)"
            % (agent, "; ".join(errors)), validated.config["limits"]["max_attempts"],
            cwd=root)
        return ok and blocked

    def read_protected(pull_request):
        # The control-plane policy is read from the diff of whatever head the
        # poll just saw: a fix pushed mid-window can bring a protected path
        # into the change, and the rule has to notice.
        if pull_request is None:
            return ()
        try:
            return ralph_review_complete.protected_for(
                pull_request, validated.config, root)
        except (OSError, ValueError, RuntimeError) as exc:
            # Failing open would let a control-plane change merge on a model
            # review alone, which is the one thing this rule exists to stop.
            sys.stderr.write("ralph: could not read the reviewed diff: %s\n" % exc)
            return ("(unknown -- the reviewed diff could not be read)",)

    def behind(pull_request):
        try:
            return ralph_review_update.behind(pull_request, root)
        except (OSError, ValueError, RuntimeError) as exc:
            # Failing open would merge on evidence nobody can vouch for. The
            # update step reads the same facts, and reports what is wrong.
            sys.stderr.write("ralph: could not compare the head with its base: "
                             "%s\n" % exc)
            return True

    stop = []
    signal.signal(signal.SIGTERM, lambda *_: stop.append(True))

    def sleep(seconds):
        # In slices: a handler that returns lets `time.sleep` run on.
        until = time.monotonic() + seconds
        while not stop and time.monotonic() < until:
            time.sleep(min(STOP_POLL_SECONDS, max(0, until - time.monotonic())))

    policy = WaitPolicy.from_config(validated.config)
    required = ralph_review_complete.required_checks(validated.config)
    deferred = ralph_config.deferred_steps(validated.config)
    try:
        result = await_review(policy, fetch=fetch, act=act, sleep=sleep,
                              stopping=lambda: bool(stop),
                              now=time.monotonic, read_comments=read_comments,
                              read_protected=read_protected,
                              approvers=ralph_review_human.approvers_from(
                                  validated.config),
                              required=required,
                              record_attempt=record_attempt, behind=behind,
                              deferred=deferred)
    except ralph_claim.ClaimLost as exc:
        # Another Slot holds the Story and its negotiation with it. The unit of
        # work is over; the Tick reads this code as "Claim lost" and records no
        # Attempt (#139).
        sys.stderr.write("REFUSED: await-review (%s)\n" % exc)
        return ralph_claim.EXIT_CLAIM_LOST
    except Parked as exc:
        print("OK: #%s %s and is parked on needs-human; it stays In Review. "
              "Unrelated Stories keep running." % (story["number"], exc))
        return EXIT_PARKED
    except Blocked as exc:
        print("OK: #%s is blocked: %s until its Attempts ran out. Unrelated "
              "Stories keep running." % (story["number"], exc))
        return EXIT_BLOCKED
    number = story.get("number", "?")
    if result.kind == STOPPED:
        print("OK: stopped waiting on #%s; the next tick resumes it" % number)
        return 128 + signal.SIGTERM
    if result.kind == EXPIRED:
        print("OK: review window closed after %.0fs on #%s (%d poll%s, %d "
              "invocation%s); a Handoff is due"
              % (result.elapsed, number, result.polls,
                 "" if result.polls == 1 else "s", result.invocations,
                 "" if result.invocations == 1 else "s"))
        missing = ralph_review_complete.missing_checks(
            seen["pull_request"], required)
        if missing:
            # Every tick waits alike on a check nothing publishes, and only an
            # operator can make CI publish it.
            print("note: no check named %s reported on the pull request's "
                  "head; CI must publish one per gating step, on pull requests "
                  "into this base" % ", ".join(missing))
        unmet = ralph_review_complete.deferred_errors(
            seen["pull_request"], deferred)
        if unmet:
            print("note: no review round starts on this head until every "
                  "gating step deferred to GitHub has passed on it")
            for error in unmet:
                print("  - %s" % error)
        if result.retries:
            # Named, because a window spent entirely on outages looks exactly
            # like a quiet one in the log otherwise -- and the two call for
            # very different operator attention.
            print("note: %d invocation%s failed on infrastructure and consumed "
                  "no Negotiation Round; the next tick resumes the same round"
                  % (result.retries, "" if result.retries == 1 else "s"))
            for error in result.errors:
                print("  - %s" % error)
        return EXIT_WINDOW_EXPIRED
    if result.kind == ESCALATE:
        print("OK: #%s is blocked after a deadlocked negotiation; a human was "
              "asked to arbitrate. Unrelated Stories keep running." % number)
        return EXIT_ESCALATED
    if result.kind == BLOCKED:
        print("OK: #%s is blocked: its model kept producing nothing usable and "
              "its Attempts ran out. Unrelated Stories keep running." % number)
        return EXIT_BLOCKED
    if result.kind == HELD:
        print("OK: #%s touches the protected control plane and is held for a "
              "human approval; it stays In Review and a later tick completes "
              "it. Unrelated Stories keep running." % number)
        return EXIT_HELD
    if result.kind == COMPLETE:
        print("OK: #%s passed both halves of the gate and was completed" % number)
        return EXIT_COMPLETED
    if result.kind == FINISH:
        print("OK: #%s's pull request was already merged; the Story was "
              "completed" % number)
        return EXIT_COMPLETED
    if result.kind == GONE:
        print("OK: nothing to negotiate for #%s; the pull request is not open "
              "for automated review" % number)
        return 0
    sys.stderr.write("FAILED: await-review (%s)\n" % result.kind)
    for error in result.errors:
        sys.stderr.write("  - %s\n" % error)
    return 1


def main(argv):
    if argv and argv[0] == "await":
        return _cmd_await(argv[1:])
    sys.stderr.write("usage: ralph_review_wait.py await STORY [CONFIG] [ROOT]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
