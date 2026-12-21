"""Answer one round of review findings with an append-only fix round (#55).

The Implementation Agent is the only role permitted to edit, commit and push,
so it -- not Ralph -- writes the fixes.  What Ralph owns is the boundary around
that: which findings are open, whether the answer is well-formed, whether the
new head really was appended rather than rewritten, and how the answer reaches
the pull request.
"""
import json
import os
import subprocess
import sys

try:
    import jsonschema
except ImportError:  # pragma: no cover - environment guard
    sys.stderr.write("ralph: jsonschema is required (pip install jsonschema)\n")
    raise

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_config  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_ledger  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_context  # noqa: E402
import ralph_review_render  # noqa: E402
import ralph_review_round  # noqa: E402
import ralph_usage  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RESPOND_PROMPT = os.path.join(REPO_ROOT, "prompts", "respond.v1.md")
DEFAULT_SCHEMA = os.path.join(REPO_ROOT, "schema", "response.schema.json")

CONTRACT_VERSION = "ralph-response/v1"

# How the round ended.
RESPONDED = "responded"
INVALID_OUTPUT = "invalid-output"
NOT_APPEND_ONLY = "not-append-only"
NO_ANSWER = "no-answer"
REFUSED = "refused"

# A response that moved nothing and left every finding unresolved (#94). Its
# own code, and not retryable: the wait must stop, the Story is escalated.
EXIT_NO_ANSWER = 18
NEEDS_HUMAN_LABEL = "needs-human"

# The tick reads the outcome as an exit code, the same contract the review
# round uses: a provider that never finished is distinguishable from an answer
# that was refused.  An answer the wrapper would not publish is the provider's
# failure and shares the review round's retryable code; rewritten history is
# not -- that is the model breaking the append-only protocol, and relaunching it
# every poll would spend an invocation each time on a branch it already
# stranded (#61).
EXIT_CODES = {
    INVALID_OUTPUT: ralph_review_round.EXIT_INVALID_OUTPUT,
    NOT_APPEND_ONLY: 2,
    NO_ANSWER: EXIT_NO_ANSWER,
    REFUSED: 2,
    ralph_agent.SESSION_EXHAUSTED: ralph_agent.EXIT_SESSION_EXHAUSTED,
    ralph_agent.INFRASTRUCTURE_FAILURE: ralph_agent.EXIT_INFRASTRUCTURE_FAILURE,
}

ACCEPTED = "accepted"
DISPUTED = "disputed"
UNRESOLVED = "unresolved"
DISPOSITIONS = (ACCEPTED, DISPUTED, UNRESOLVED)


class RespondResult:
    def __init__(self, ok, errors, kind, head=None, new_head=None,
                 response=None, usage_event=None):
        self.ok = ok
        self.errors = errors
        self.kind = kind
        self.head = head
        self.new_head = new_head
        self.response = response
        # What this answer's invocation cost (#62), or None when it made none.
        self.usage_event = usage_event


def no_answer_errors(answer, head, new_head):
    """Refuse a round that answered nothing: no commit, every finding unresolved.

    That is not an answer -- it spends a round and leaves the negotiation
    exactly where it was, which is how autopilot_controller PR #94 answered
    one head seventeen times. A dispute, even with no commit, *is* an answer:
    it carries evidence the next round adjudicates.
    """
    dispositions = [d.get("disposition") for d in answer.get("dispositions") or []]
    if new_head == head and dispositions and all(d == UNRESOLVED for d in dispositions):
        return ["dispositions: every finding of round %s is unresolved and %s gained "
                "no commit; that answers nothing, so it is refused and escalated"
                % (answer.get("round"), head)]
    return []


def escalation_plan(story, answer, errors, handle=None):
    """Explain on the Story, then park it on needs-human (#114: only this Story waits).

    The notice goes first: a halt nobody can see the reason for is worse than
    a reason posted a moment before the halt.
    """
    number = str(story["number"])
    notice = "\n".join([
        "## Ralph cannot proceed: the review round was not answered",
        "",
        "The Implementation Agent answered round %s of %s with no commit and every "
        "finding unresolved. That is not an answer, so Ralph refused it rather "
        "than spend another round, and needs a human to decide what happens next."
        % (answer.get("round"), answer.get("head")),
        "",
    ] + ["- %s" % error for error in errors] + ([
        "", "@%s" % handle.lstrip("@")] if handle else []))
    return [["gh", "issue", "comment", number, "--body", notice],
            ["gh", "issue", "edit", number, "--add-label", NEEDS_HUMAN_LABEL]]


def open_findings(result):
    """The findings this round must answer."""
    return list((result or {}).get("findings") or [])


def respond_prompt(result, context, prompt_path=RESPOND_PROMPT):
    """The instructions, the findings to answer, then the evidence.

    The findings are handed over as the contract JSON the reviewer emitted, not
    as the Markdown they were rendered into: the agent answers by identifier,
    and identifiers survive verbatim.
    """
    with open(prompt_path, **ralph_review_context.TEXT) as fh:
        instructions = fh.read().rstrip()
    return "%s\n\n---\n\n## Open findings (round %s, commit %s)\n\n```json\n%s\n```\n\n---\n\n%s" % (
        instructions, result.get("round"), result.get("head"),
        json.dumps({"findings": open_findings(result)}, indent=2), context)


def validate_response(payload, result, schema_path=DEFAULT_SCHEMA):
    """Validate one response against the contract and the round it answers.

    Two things must hold, and neither is checkable from the payload alone: the
    response answers *this* round's exact commit, and it accounts for every
    finding that round raised -- exactly once, and none it never raised. A
    partial answer would leave the loop unable to say whether a blocker was
    handled, which is the one thing the record exists to state.
    """
    if not isinstance(payload, dict):
        return ["(root): response payload must be an object"]
    with open(schema_path, **ralph_review_context.TEXT) as fh:
        schema = json.load(fh)
    errors = sorted(jsonschema.Draft7Validator(schema).iter_errors(payload),
                    key=lambda e: list(e.absolute_path))
    if errors:
        return [ralph_config.format_error(error) for error in errors]

    problems = []
    if payload["head"] != result.get("head"):
        problems.append(
            "head: the response answers %s but the review judged %s"
            % (payload["head"], result.get("head")))

    open_ids = [f.get("id") for f in open_findings(result)]
    answered = [d["id"] for d in payload["dispositions"]]
    for index, ident in enumerate(answered):
        if ident not in open_ids:
            problems.append("dispositions/%d/id: %r was not raised by round %s"
                            % (index, ident, result.get("round")))
        elif answered.count(ident) > 1:
            problems.append("dispositions/%d/id: %r is answered more than once"
                            % (index, ident))
    for ident in open_ids:
        if ident not in answered:
            problems.append("dispositions: finding %r has no disposition" % ident)
    return problems


def accepted(response):
    """The dispositions claiming a fix was made."""
    return [d for d in (response or {}).get("dispositions") or []
            if d.get("disposition") == ACCEPTED]


def append_only_errors(response, reviewed_head, new_head, checkout):
    """Check the branch grew from the reviewed commit rather than replacing it.

    This is the invariant, verified rather than trusted: the reviewed commit
    must still be reachable from the new head. An amend, a rebase or a
    force-push all fail exactly this test, and each of them would strand the
    review threads, the checks and the commit evidence that cite it.

    The head and the dispositions must also agree in both directions. An
    accepted finding with an unchanged head is a fix nobody made; a moved head
    with nothing accepted is a change nobody asked for -- a dispute argues from
    evidence, it does not quietly edit the code it is arguing about.
    """
    if new_head == reviewed_head:
        if accepted(response):
            return ["head: %d finding(s) were accepted but the head is still "
                    "%s; an accepted finding needs a fix commit behind it"
                    % (len(accepted(response)), reviewed_head)]
        return []
    if not accepted(response):
        return ["head: the head moved to %s but no finding was accepted; a "
                "dispute or an unresolved finding changes no code" % new_head]
    if not checkout.is_ancestor(reviewed_head, new_head):
        return ["head: %s is not a descendant of the reviewed commit %s; fixes "
                "must be appended, never amended or force-pushed"
                % (new_head, reviewed_head)]
    return []


def _thread_for(finding_id, review_comments):
    """The inline thread carrying *finding_id*, if the finding had a location.

    Threads are matched on the rendered heading Ralph itself wrote (`**F-3**`),
    so a finding id appearing inside someone's prose cannot claim the thread.
    """
    heading = "**%s**" % finding_id
    for comment in review_comments or []:
        if ((comment or {}).get("body") or "").lstrip().startswith(heading):
            return comment
    return None


def disposition_body(disposition):
    """One answered finding as Markdown, wherever the answer is written.

    A dispute's evidence travels with it. The reply and the consolidated
    comment are the only places a human -- or the next fresh reviewer -- meets
    the argument, so an evidence-free dispute must not be able to look like a
    reasoned one anywhere.
    """
    lines = ["**%s** — %s" % (disposition["id"], disposition["disposition"]),
             "", disposition["note"]]
    if disposition.get("evidence"):
        lines += ["", "- _Evidence_: %s" % disposition["evidence"]]
    return "\n".join(lines)


def reply_commands(response, review_comments, pull_number):
    """One reply per answered finding that has a thread to answer in.

    A cross-cutting finding was rendered in the review body and has no thread;
    it is answered by the consolidated record instead of being forced into an
    inline reply it does not belong in.
    """
    commands = []
    for disposition in (response or {}).get("dispositions") or []:
        thread = _thread_for(disposition["id"], review_comments)
        if thread is None:
            continue
        commands.append([
            "gh", "api", "--method", "POST",
            "repos/{owner}/{repo}/pulls/%s/comments/%s/replies"
            % (pull_number, thread["id"]),
            "-f", "body=" + disposition_body(disposition),
        ])
    return commands


def response_comment(response, new_head, usage_event=None):
    """The consolidated answer on the pull request: prose, for people.

    The machine record is *not* here. It goes on the Story (`record_command`),
    where `needs_review` and every other stage read negotiation state: posted
    here, a round never read as answered and the responder was relaunched on
    every poll (autopilot_controller #64, PR #94: one head answered 17 times).
    """
    lines = [
        "Ralph implementation response — round %s" % response["round"],
        "",
        "Implementing model: `%s`" % response["model"],
        "Reviewed commit: %s" % response["head"],
        "New head: %s" % new_head,
        "",
        response["summary"],
        "",
    ]
    for disposition in response["dispositions"]:
        lines += [disposition_body(disposition), ""]
    footer = ralph_ledger.usage_footer(usage_event)
    if footer:
        lines += ["---", "", footer, ""]
    return "\n".join(lines).rstrip() + "\n"


def record_command(story_number, response):
    """Record the answer on the Story, where the negotiation state is read."""
    return ["gh", "issue", "comment", str(story_number), "--body",
            ralph_review.response_record(response)]


def conduct(story, pull_request, result, context, launch, publish, checkout):
    """Run one response round; return a RespondResult."""
    head = pull_request.get("headRefOid")
    outcome, errors = launch(respond_prompt(result, context))
    if outcome is None:
        return RespondResult(False, errors, REFUSED, head=head)
    # Accounted for the moment the invocation happened, whatever it produced
    # -- an answer that could not be published still spent the tokens (#62).
    event = ralph_usage.invocation_event(
        outcome.usage, role="implementation", phase=ralph_usage.RESPONSE,
        model=outcome.model, provider=outcome.provider,
        story=story.get("number"), pull_request=pull_request.get("number"),
        round_no=(result or {}).get("round"), head=head)
    if outcome.kind != ralph_agent.NORMAL:
        return RespondResult(False, ralph_agent.failure_report(
                                 "implementation agent", outcome),
                             outcome.kind, head=head, usage_event=event)
    answer = ralph_review_round.extract_result(outcome.output)
    if isinstance(answer, dict):
        # The record names the model that *ran*, as the ledger does -- never
        # the one the agent believes it is (PR #94 recorded `gpt-5` while
        # `gpt-5.6-sol` was launched).
        answer["model"] = outcome.model or answer.get("model")
    errors = validate_response(answer, result)
    if errors:
        return RespondResult(False, errors, INVALID_OUTPUT, head=head,
                             usage_event=event)
    new_head = checkout.head()
    errors = no_answer_errors(answer, head, new_head)
    if errors:
        return RespondResult(False, errors, NO_ANSWER, head=head, new_head=new_head,
                             response=answer, usage_event=event)
    errors = append_only_errors(answer, head, new_head, checkout)
    if errors:
        return RespondResult(False, errors, NOT_APPEND_ONLY, head=head,
                             new_head=new_head, response=answer,
                             usage_event=event)
    ok, errors = publish(answer, new_head, event)
    return RespondResult(ok, errors, RESPONDED, head=head, new_head=new_head,
                         response=answer, usage_event=event)


class Checkout:
    """The two git facts a response round needs, read from a real checkout.

    With ``branch`` (the pull request's own head branch) the head is read from
    that branch's ref, not from whatever the checkout has checked out: the
    Implementation Agent may have committed in a separate worktree while the
    orchestration checkout sits on an unrelated branch, whose ``HEAD`` is then
    no evidence at all of what the Story's branch now holds.
    """

    def __init__(self, root, branch=None):
        self.root = root
        self.branch = branch

    def ref(self):
        return "refs/heads/%s" % self.branch if self.branch else "HEAD"

    def push_command(self, new_head):
        """Publish *new_head* to the Story's branch -- by name when known."""
        if self.branch:
            return ["git", "push", "origin",
                    "%s:%s" % (self.ref(), self.ref())]
        return ["git", "push", "origin", "HEAD"]

    def _git(self, args):
        return subprocess.run(["git"] + args, cwd=self.root,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              **ralph_review_context.TEXT)

    def checkout_story_branch(self):
        """Use the Tick's checkout/sync policy before launching a fix agent.

        A review fixes an existing PR branch: using it as both fallback names
        prevents creating a missing Story branch from an unrelated base.
        """
        if not self.branch:
            raise RuntimeError("headRefName: the pull request has no head branch")
        script = os.path.join(os.path.dirname(__file__), "ralph_checkout.sh")
        proc = subprocess.run(
            ["bash", "-euc", 'log() { echo "ralph: $*" >&2; }; '
             'source "$1"; checkout_story_branch "$2" "$2" "$2"',
             "review-checkout", script, self.branch], cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            **ralph_review_context.TEXT)
        if proc.returncode:
            raise RuntimeError(proc.stdout.strip() or "git checkout failed")

    def head(self):
        proc = self._git(["rev-parse", "--verify", self.ref()])
        if proc.returncode:
            raise RuntimeError(proc.stdout.strip() or "git rev-parse failed")
        return proc.stdout.strip()

    def is_ancestor(self, old, new):
        return self._git(["merge-base", "--is-ancestor", old, new]).returncode == 0


def _gh(args, cwd):
    proc = subprocess.run(["gh"] + list(args), cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, **ralph_review_context.TEXT)
    if proc.returncode:
        raise RuntimeError(proc.stdout.strip() or "gh command failed")
    return proc.stdout


# The negotiation's durable state is read in one place (#53), and every stage
# that needs it reads it there rather than growing its own gh spelling.
story_comments = ralph_review_round.story_comments


review_threads = ralph_review_round.review_threads


def _load(path):
    if path == "-":
        return json.load(sys.stdin)
    with open(path, **ralph_review_context.TEXT) as fh:
        return json.load(fh)


def _cmd_respond(rest):
    args, pr_path = [], None
    i = 0
    while i < len(rest):
        if rest[i] == "--pr":
            if i + 1 >= len(rest):
                sys.stderr.write("ralph: --pr requires a PATH\n")
                return 2
            i += 1
            pr_path = rest[i]
        elif rest[i].startswith("--"):
            sys.stderr.write("ralph: unknown option: %s\n" % rest[i])
            return 2
        else:
            args.append(rest[i])
        i += 1
    if not 1 <= len(args) <= 3:
        sys.stderr.write(
            "usage: ralph --respond-review STORY [CONFIG] [ROOT] [--pr PATH]\n")
        return 2
    story_path = args[0]
    config_path = args[1] if len(args) > 1 and args[1] else ".ralph.yml"
    root = os.path.abspath(args[2] if len(args) > 2 and args[2] else os.getcwd())

    validated = ralph_config.load_and_validate(config_path)
    if not validated.ok:
        sys.stderr.write("INVALID CONFIG: %s\n" % config_path)
        for error in validated.errors:
            sys.stderr.write("  - %s\n" % error)
        return 2
    try:
        story = _load(story_path)
        if pr_path:
            pull_request, errors = _load(pr_path), []
        else:
            pull_request, errors = ralph_review_round.discover_pull_request(
                story, cwd=root)
        if pull_request is not None:
            comments = story_comments(story["number"], root)
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not read the round's inputs: %s\n" % exc)
        return 2
    if pull_request is None:
        sys.stderr.write("REFUSED: respond-review\n")
        for error in errors:
            sys.stderr.write("  - %s\n" % error)
        return 2

    return respond_to_review(story, pull_request, validated.config, root,
                             comments=comments)


def respond_to_review(story, pull_request, config, root, comments=None):
    """Answer the recorded review of this head; return an exit code.

    Shared by `--respond-review` and the in-tick wait (#54), so a round started
    by a poll and one started by hand take exactly the same path.
    """
    head = pull_request.get("headRefOid")
    if comments is None:
        try:
            comments = story_comments(story["number"], root)
        except (OSError, ValueError, RuntimeError) as exc:
            sys.stderr.write("ralph: could not read the Story's rounds: %s\n" % exc)
            return 2
    result = ralph_review.latest_result(comments, head)
    if result is None:
        sys.stderr.write("REFUSED: respond-review\n  - review: no recorded "
                         "review of %s to answer\n" % head)
        return 2
    if ralph_review.needs_review(pull_request, comments):
        # Every round this head has had is already answered. What it is owed is
        # a fresh reviewer's adjudication, not a second answer to a settled
        # question -- and answering anyway would spend an invocation on one.
        sys.stderr.write("REFUSED: respond-review\n  - review: round %s of %s "
                         "is already answered; the next move is a fresh "
                         "review\n" % (result.get("round"), head))
        return 2
    if result.get("verdict") != "request_changes":
        sys.stderr.write("REFUSED: respond-review\n  - verdict: round %s "
                         "returned %r; there is nothing to answer\n"
                         % (result.get("round"), result.get("verdict")))
        return 2

    try:
        context, _diff = ralph_review_context.bundle_for(
            story, pull_request, result.get("round", 1), root,
            comments=comments, for_role="implementation")
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not assemble review context: %s\n" % exc)
        return 2
    if not context.ok:
        sys.stderr.write("REFUSED: respond-review\n")
        for error in context.errors:
            sys.stderr.write("  - %s\n" % error)
        return 2

    checkout = Checkout(root, pull_request.get("headRefName"))
    try:
        checkout.checkout_story_branch()
    except (OSError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not check out the PR headRefName branch: %s\n" % exc)
        return 2

    def launch(prompt):
        return ralph_agent.launch_role(config, "implementation", prompt,
                                       story=story)

    lost = []

    def publish(answer, new_head, usage_event=None):
        # Fenced again (#139, F-2): the Implementation Agent has just run, and
        # an invocation can outlast a lease. Before the push, so a Slot that
        # lost the Story mid-invocation moves neither its branch nor its
        # threads.
        try:
            ralph_claim.fence_mutation(story.get("number"), root)
        except ralph_claim.ClaimLost as exc:
            lost.append(str(exc))
            return False, ["%s; nothing was pushed or replied" % exc]
        # The push comes first: until the fix is on the remote there is no new
        # head for CI and the next review round to judge, and the replies would
        # describe commits nobody else can see. Never --force -- the invariant
        # this round is built on is that the branch only grows.
        number = pull_request["number"]
        pushed = ralph_review_render.run_plan([checkout.push_command(new_head)],
                                              cwd=root)
        if not pushed.ok:
            return False, ["git push failed: %s"
                           % (pushed.failed.output.strip() or "unknown error")]
        # Replies next, then the consolidated answer, and the Story's record
        # last: the record is the loop's signal that this head is answered, so
        # it is written only once the answer is actually on the pull request.
        try:
            threads = review_threads(number, root)
        except (ValueError, RuntimeError) as exc:
            return False, ["could not read the review threads: %s" % exc]
        commands = reply_commands(answer, threads, number)
        commands.append(["gh", "pr", "comment", str(number), "--body",
                         response_comment(answer, new_head,
                                          usage_event=usage_event)])
        commands.append(record_command(story["number"], answer))
        run = ralph_review_render.run_plan(commands, cwd=root)
        if not run.ok:
            return False, ["%s: exit %d" % (" ".join(run.failed.args),
                                            run.failed.returncode)]
        return True, []

    outcome = conduct(story, pull_request, result, context.text, launch,
                      publish, checkout)
    ralph_usage.emit(outcome.usage_event)
    ralph_ledger.record(story.get("number"), outcome.usage_event, cwd=root,
                        comments=comments)
    if lost:
        # After the ledger row: the invocation happened and its tokens were
        # spent, which is the one issue write no Claim covers.
        sys.stderr.write("REFUSED: respond-review (%s)\n" % lost[0])
        return ralph_claim.EXIT_CLAIM_LOST
    if not outcome.ok:
        # A refused or missing answer never reached `publish`, so its fence
        # never ran, and what follows writes: an Attempt, an escalation
        # (#139, F-2 of round 2). Asked here, a takeover inside the
        # invocation leaves the new holder's Story alone.
        try:
            ralph_claim.fence_mutation(story.get("number"), root)
        except ralph_claim.ClaimLost as exc:
            sys.stderr.write("REFUSED: respond-review (%s)\n" % exc)
            return ralph_claim.EXIT_CLAIM_LOST
    if outcome.ok:
        print("OK: answered round %s of #%s; %s is now %s"
              % (result.get("round"), story["number"], outcome.head,
                 outcome.new_head))
        return 0
    sys.stderr.write("REFUSED: respond-review (%s)\n" % outcome.kind)
    for error in outcome.errors:
        sys.stderr.write("  - %s\n" % error)
    if outcome.kind == NOT_APPEND_ONLY:
        # Refusing it is right; forgetting it is not. Unrecorded, the next tick
        # launched the responder again, forever (#100). A rewritten head is the
        # model breaking the protocol, so it spends an Attempt, and
        # limits.max_attempts ends the Story instead of the budget.
        ok, blocked = ralph_failure.record_attempt(
            story["number"], "the response to round %s rewrote history (%s)"
            % (result.get("round"), "; ".join(outcome.errors)),
            ((config or {}).get("limits") or {}).get(
                "max_attempts", ralph_failure.DEFAULT_MAX_ATTEMPTS), cwd=root)
        if blocked:
            print("BLOCKED: #%s ran out of Attempts rewriting history" % story["number"])
        elif not ok:
            sys.stderr.write("ralph: could not record the Attempt for #%s\n"
                             % story["number"])
    if outcome.kind == NO_ANSWER:
        handle = ((config or {}).get("notify") or {}).get("github")
        run = ralph_review_render.run_plan(
            escalation_plan(story, outcome.response, outcome.errors, handle), cwd=root)
        if not run.ok:
            sys.stderr.write("ralph: could not escalate #%s: %s\n"
                             % (story["number"], run.failed.output.strip()))
            return 1
        print("ESCALATED: #%s needs a human; round %s was not answered"
              % (story["number"], result.get("round")))
    return EXIT_CODES.get(outcome.kind, 2)


def main(argv):
    if argv and argv[0] == "respond":
        return _cmd_respond(argv[1:])
    sys.stderr.write("usage: ralph_review_respond.py respond STORY [CONFIG] "
                     "[ROOT] [--pr PATH]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
