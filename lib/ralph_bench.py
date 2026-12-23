"""Agent Bench Verification: a Bench Agent verifies one HIL Story (ADR-0012).

`ralph --bench-story` runs one Bench Agent for a Story at `state:awaiting-bench`,
detached at the Story's bench anchor, and acts on its `ralph-bench/v1` Bench
Report. A `pass` closes the Story as Passing. A `fail` sends it back to
`state:ready` with a bench-fail comment, for rework (#186). A `needs-human` parks
it on `needs-human`, naming only the steps that need a person. `continuing` leaves
it where it is until the report's next check, when another Bench Agent goes on
with the run from the earlier reports (#187). A missing or invalid report is an
infrastructure failure: nothing is written, and a later Tick tries again.

The report is posted before it is acted on, so a run whose outcome could not be
completed is finished from the recorded report, never by driving the bench again.
"""
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_afk  # noqa: E402
import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_config  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_ledger  # noqa: E402
import ralph_review_complete  # noqa: E402
import ralph_review_render  # noqa: E402
import ralph_review_round  # noqa: E402
import ralph_story  # noqa: E402
import ralph_usage  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(REPO_ROOT, "schema", "bench.schema.json")
BENCH_PROMPT = os.path.join(REPO_ROOT, "prompts", "bench.v1.md")

PROCEDURE_HEADING = "Bench Test Procedure"
REPORT_MARKER_TEMPLATE = "<!-- ralph-bench-report:v1 anchor=%s -->"
# The record is the *last* json fence and closes the comment: the evidence above
# it is raw bench output, which may hold a json fence of its own.
_REPORT = re.compile(r"\A<!-- ralph-bench-report:v1 anchor=([0-9a-f]{40}) -->"
                     r".*\n```json\n(.*?)\n```\s*</details>\s*\Z", re.S)
_ANCHOR = re.compile(r"\ABench anchor: ([0-9a-f]{40})\b")
# The bench-fail comment (#186): it starts rework, and shows that the failing
# report it follows has been acted on.
BENCH_FAIL_MARKER_TEMPLATE = "<!-- ralph-bench-fail:v1 anchor=%s -->"
BENCH_FAIL_PREFIX = "<!-- ralph-bench-fail:v1"
_PULL_REF = re.compile(r"\brefs/pull/(\d+)/head\b")

# The report is posted as one issue comment, which GitHub caps at 65536
# characters, and it is shown there twice: readable, and as the record.
MAX_REPORT_BYTES = 25000

MAX_STEP_TITLE = 200    # of a step's own text, where a comment names the step

# Who may have written an anchor or a report Ralph acts on. Both decide what
# runs on real hardware, and anyone may comment on a public issue.
TRUSTED_ASSOCIATIONS = ("OWNER", "MEMBER", "COLLABORATOR")

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class Validation:
    def __init__(self, ok, errors, report=None):
        self.ok = ok
        self.errors = errors
        self.report = report


def _trusted_bodies(comments):
    for comment in comments or []:
        # A comment that does not say who wrote it is a stranger's.
        if (comment.get("authorAssociation") in TRUSTED_ASSOCIATIONS
                or comment.get("viewerDidAuthor") is True):
            yield comment.get("body") or ""


def bench_anchor(comments):
    """(sha, pull request number or None) of the latest bench anchor, or None."""
    found = None
    for body in _trusted_bodies(comments):
        match = _ANCHOR.match(body)
        if match:
            pull = _PULL_REF.search(body)
            found = (match.group(1), int(pull.group(1)) if pull else None)
    return found


def _now():
    return datetime.datetime.now(datetime.timezone.utc)


def _time(text):
    return datetime.datetime.strptime(text, TIME_FORMAT).replace(
        tzinfo=datetime.timezone.utc)


def procedure_digest(text):
    """What ties a recorded report to the procedure text it was run from."""
    return hashlib.sha256(text.encode()).hexdigest()


def recorded_reports(comments, anchor, text):
    """(reports, trusted comments after the last one): every valid Bench Report
    recorded for *anchor* and the procedure *text*, oldest first.

    A record is held to the contract again, as strictly as the agent's own
    output: a comment can be edited, and so can the procedure it reported on. A
    result says nothing about a step that has since been rewritten, so a report
    on another text, or one that does not say which, is not believed.
    """
    steps, digest = step_count(text), procedure_digest(text)
    found, later = [], []
    for body in _trusted_bodies(comments):
        later.append(body)
        match = _REPORT.match(body)
        if match and match.group(1) == anchor:
            try:
                record = json.loads(match.group(2))
            except ValueError:
                continue
            if not isinstance(record, dict) or record.pop("procedure", None) != digest:
                continue
            model = record.pop("model", None)
            checked = validate_report(record, anchor, steps)
            if isinstance(model, str) and model.strip() and checked.ok:
                found.append(dict(checked.report, model=model))
                later = []
    return found, later if found else []


def acted_on(later):
    """Whether a recorded `fail` or `needs-human` report already had its outcome,
    given the trusted comments after it.

    One that did not is completed from the record. One that did is history: the
    Story is awaiting the bench again because a person put it back.
    """
    return any(body.startswith((BENCH_FAIL_PREFIX, ralph_failure.PARKED_MARKER))
               for body in later)


def latest_report(comments, anchor, text):
    """The latest of `recorded_reports`, or None."""
    return (recorded_reports(comments, anchor, text)[0] or [None])[-1]


def _pending_check(report, now):
    """The next check of a `continuing` *report* while it is ahead, else None."""
    if report and report["verdict"] == "continuing" and _time(report["next_check"]) > now:
        return report["next_check"]
    return None


def not_due_until(body, comments, now=None):
    """When the bench run of a Story is next due, or None when it is due now.

    Only the latest report for the current anchor and procedure can hold a Story
    back, so rework, which records a new anchor, starts a fresh run at once, and
    so does an edited procedure.
    """
    found = bench_anchor(comments)
    if found is None:
        return None
    return _pending_check(
        latest_report(comments, found[0], procedure(body)), now or _now())


def _unfenced(lines):
    """(line, is it outside a code fence) for each line."""
    fence = None
    for line in lines:
        mark = re.match(r"\s*(`{3,}|~{3,})", line)
        if fence is None and mark:
            fence = mark.group(1)
            yield line, False
        elif fence is not None:
            if mark and mark.group(1).startswith(fence) and not line.strip(" \t" + fence[0]):
                fence = None
            yield line, False
        else:
            yield line, True


def procedure(body):
    """The Story's Bench Test Procedure, verbatim; "" when it has none."""
    kept, level = [], 0
    for line, plain in _unfenced((body or "").splitlines()):
        heading = re.match(r"\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$", line) if plain else None
        if heading and not level:
            if heading.group(2).lower() == PROCEDURE_HEADING.lower():
                level = len(heading.group(1))
            continue
        if heading and len(heading.group(1)) <= level:
            break
        if level:
            kept.append(line)
    return "\n".join(kept).strip("\n")


def step_titles(text):
    """The first line of each step of a procedure: its top-level list items,
    numbered or bulleted. An item indented to the text of the one above it is a
    detail of it.
    """
    titles, content = [], None        # content: the column the last step's text is in
    for line, plain in _unfenced(text.splitlines()):
        if not plain or not line.strip():
            continue
        item = re.match(r"( {0,3})(?:\d+[.)]|[-*+])\s+(?=\S)", line)
        if item and (content is None or len(item.group(1)) < content):
            titles.append(line[item.end():].strip())
            content = item.end()
        elif not line.startswith(" "):
            content = None          # a heading or paragraph ends the list
    return titles


def step_count(text):
    return len(step_titles(text))


def validate_report(payload, anchor, steps, now=None):
    """Validate one Bench Report against the run it claims to describe.

    *steps* is the procedure's step count. The report never decides it: with
    none to count, no report can show that every step ran. *now* is given for a
    new report, whose next check must be ahead of it; the next check of a
    recorded one may have passed. Refused whole, never repaired; the accepted
    report only has its step numbers as `int`, because JSON Schema counts 1.0 as
    an integer too.
    """
    if not isinstance(payload, dict):
        return Validation(False, ["(root): the Bench Agent returned no Bench Report"])
    if len(json.dumps(payload).encode()) > MAX_REPORT_BYTES:
        return Validation(False, ["(root): the report is over the %d-byte limit"
                                  % MAX_REPORT_BYTES])
    import jsonschema
    with open(SCHEMA) as fh:
        validator = jsonschema.Draft7Validator(json.load(fh))
    errors = sorted(validator.iter_errors(payload), key=lambda e: list(e.absolute_path))
    if errors:
        return Validation(False, [ralph_config.format_error(e) for e in errors])

    errors = []
    if payload["anchor"] != anchor:
        errors.append("anchor: the report is about %s, not the bench anchor %s"
                      % (payload["anchor"], anchor))
    numbers = [entry["step"] for entry in payload["steps"]]
    expected = list(range(1, steps + 1))
    if not steps:
        errors.append("steps: the procedure has no list items to count as steps")
    elif numbers != expected:
        errors.append("steps: expected one entry for each of steps 1-%d, in order; got %s"
                      % (len(expected), ", ".join(map(str, numbers))))
    results = {entry["result"] for entry in payload["steps"]}
    verdict = payload["verdict"]
    if verdict == "pass" and results != {"passed"}:
        errors.append("verdict: 'pass' requires every step to be passed; got %s"
                      % ", ".join(sorted(results - {"passed"})))
    if verdict == "fail" and "failed" not in results:
        errors.append("verdict: 'fail' requires at least one failed step")
    if verdict == "needs-human" and ("needs-human" not in results or "failed" in results):
        errors.append("verdict: 'needs-human' requires a needs-human step and no failed one")
    if verdict == "continuing" and ("skipped" not in results or "failed" in results):
        errors.append("verdict: 'continuing' requires a skipped step, the one still "
                      "under way, and no failed one")
    errors += _next_check_errors(payload, now)
    if errors:
        return Validation(False, errors)
    return Validation(True, [], dict(payload, steps=[
        dict(entry, step=int(entry["step"])) for entry in payload["steps"]]))


def _next_check_errors(payload, now):
    next_check = payload.get("next_check")
    if payload["verdict"] != "continuing":
        return [] if next_check is None else [
            "next_check: only a 'continuing' report has one"]
    if next_check is None:
        return ["next_check: 'continuing' requires the time of the next check"]
    try:
        due = _time(next_check)
    except ValueError:
        return ["next_check: %s is not a date and time" % next_check]
    if now is not None and due <= now:
        return ["next_check: %s is not in the future (it is %s)"
                % (next_check, now.strftime(TIME_FORMAT))]
    return []


def _earlier_runs(reports, later):
    """The prompt's account of the earlier reports and what people said since."""
    lines = ["## Earlier Bench Reports", ""]
    if not reports:
        return lines + ["None: this is the first run of this procedure at this anchor.", ""]
    # As JSON the evidence, which is raw output, cannot end its fence.
    lines += ["```json", json.dumps(list(reports), indent=2), "```",
              "", "## Comments since the last report", ""]
    said = [body for body in later
            if not body.lstrip().startswith(ralph_failure.RALPH_COMMENT_PREFIX)]
    for body in said:
        lines += ["> " + line for line in body.splitlines()] + [""]
    return lines + ([] if said else ["None.", ""])


def bench_prompt(story, anchor, instructions=None, prompt_path=BENCH_PROMPT,
                 earlier=(), later=(), now=None):
    """What one Bench Agent is told: the shipped prompt and this Story's bench.

    *earlier* is the reports already recorded for this anchor and procedure,
    oldest first, and *later* what trusted people wrote after the last of them.
    """
    with open(prompt_path) as fh:
        template = fh.read().rstrip()
    text = procedure(story.get("body"))
    return "\n".join([
        template, "", "---", "",
        "Story: #%s %s" % (story["number"], story.get("title") or ""),
        "Bench anchor: %s" % anchor,
        "Procedure steps: %d" % step_count(text),
        "Current time: %s" % (now or _now()).strftime(TIME_FORMAT),
        "", "## Bench Instructions", "",
        (instructions or "").strip("\n") or "The project configured no bench instructions.",
        "", "## Bench Test Procedure", "", text, ""]
        + _earlier_runs(earlier, later))


def _quoted(title, text):
    """*text* under a bold title, in a code fence it cannot close."""
    longest = max(map(len, re.findall(r"`+", text)), default=0)
    fence = "`" * max(4, longest + 1)
    return ["", "**%s**" % title, "", fence + "text", text, fence]


def report_comment(report, model, text):
    """The issue comment that records a valid Bench Report on the procedure *text*.

    Evidence is quoted in code fences: it is raw output, and must not render as
    markdown or notify anyone it happens to mention.
    """
    lines = [REPORT_MARKER_TEMPLATE % report["anchor"], "",
             "## Bench Report: %s" % report["verdict"], "",
             "Bench Agent model: `%s`. Verified commit: %s." % (model, report["anchor"])]
    if "next_check" in report:
        lines += ["", "Next check: %s." % report["next_check"]]
    for title, quoted in [("Summary", report["summary"])] + [
            ("Step %d: %s" % (e["step"], e["result"]), e["evidence"])
            for e in report["steps"]]:
        lines += _quoted(title, quoted)
    record = json.dumps(dict(report, model=model, procedure=procedure_digest(text)),
                        indent=2, sort_keys=True)
    return "\n".join(lines + ["", "<details><summary>Record</summary>", "",
                              "```json", record, "```", "", "</details>"])


def steps_with(report, result, story):
    """Markdown naming each step of *report* with *result*, and its evidence."""
    titles = step_titles(procedure(story.get("body")))
    lines = []
    for entry in report["steps"]:
        if entry["result"] == result:
            title = titles[entry["step"] - 1]
            if len(title) > MAX_STEP_TITLE:
                title = title[:MAX_STEP_TITLE] + "..."
            lines += _quoted("Step %d" % entry["step"],
                             "%s\n\n%s" % (title, entry["evidence"]))
    return "\n".join(lines).strip("\n")


def bench_fail_plan(story, report):
    """The commands that send a bench-failed Story back for rework.

    The comment goes first: a Story back at `state:ready` without the reason
    would be implemented again blind.
    """
    number = str(story["number"])
    body = "\n".join([
        BENCH_FAIL_MARKER_TEMPLATE % report["anchor"], "",
        "## Bench failed", "",
        "A Bench Agent (model `%s`) ran the Bench Test Procedure at the bench anchor "
        "%s and observed a failure. The Story goes back to `state:ready` for rework. "
        "The failed steps:" % (report["model"], report["anchor"]), "",
        steps_with(report, "failed", story), "",
        "The full Bench Report is above."])
    return [["gh", "issue", "comment", number, "--body", body],
            ["gh", "issue", "edit", number, "--add-label", "state:ready",
             "--remove-label", "state:awaiting-bench"]]


def close_command(number, report, note=""):
    return ["gh", "issue", "close", str(number), "--comment",
            "Bench-verified by a Bench Agent (model `%s`) at the bench anchor %s; "
            "marked Passing (HIL).%s See its Bench Report above."
            % (report["model"], report["anchor"], note)]


def _run(args, root):
    return subprocess.run(args, cwd=root, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, text=True)


def checkout_anchor(anchor, pull, root):
    """Detach *root* at the bench anchor. Returns errors, [] when it is there.

    Refuses over uncommitted changes: they would be verified along with the
    anchor, and discarding them is not this command's decision.
    """
    dirty = _run(["git", "status", "--porcelain", "--untracked-files=no"], root)
    if dirty.returncode or dirty.stdout.strip():
        return ["checkout: uncommitted changes in %s" % root]

    def present():
        return _run(["git", "cat-file", "-e", anchor + "^{commit}"], root).returncode == 0

    # GitHub keeps a pull request's commits on its own ref once the branch is gone.
    fetches = [["git", "fetch", "-q", "origin"]]
    if pull is not None:
        fetches.append(["git", "fetch", "-q", "origin", "refs/pull/%d/head" % pull])
    for fetch in fetches:
        if present():
            break
        _run(fetch, root)
    moved = _run(["git", "checkout", "-q", "--detach", anchor], root)
    if moved.returncode:
        return ["checkout: cannot check out the bench anchor %s: %s"
                % (anchor, moved.stdout.strip())]
    return []


def _execute(commands, root, what):
    run = ralph_review_render.run_plan(commands, cwd=root)
    if not run.ok:
        sys.stderr.write("FAILED: bench-story (%s): %s\n"
                         % (what, run.failed.output.strip()))
    return run.ok


def _park(story, need, config, root):
    plan = ralph_failure.park_plan(story, need, config["notify"]["github"])
    if not _execute(plan.commands, root, "could not park the Story"):
        return 1
    print("OK: #%s is parked on needs-human" % story["number"])
    return 0


def _orphan_merge(story, comments, report, config, root):
    """Merge a verified Orphan Story. Returns (pull request, None), or
    (None, what a person has to do) when it must not or cannot be merged.

    An Orphan is parked for the bench unmerged, and a closed Orphan means "in
    the base branch" to every Story that depends on it, so it is merged before
    it is closed -- and only at the commit the bench verified.
    """
    pull_request, errors = ralph_review_round.discover_pull_request(story, cwd=root)
    if pull_request is None:
        merged = ralph_review_round.discover_merged_pull_request(story, cwd=root)
        if merged is not None and merged.get("headRefOid") == report["anchor"]:
            return merged, None         # an earlier run merged it, then stopped
        return None, "; ".join(errors)
    if pull_request.get("headRefOid") != report["anchor"]:
        return None, ("pull request #%s is now at %s, which the bench did not verify"
                      % (pull_request["number"], pull_request.get("headRefOid")))
    gate = ralph_review_complete.gate_for(
        pull_request, comments,
        protected=ralph_review_complete.protected_for(pull_request, config, root),
        required=ralph_review_complete.required_checks(config))
    if not gate.ok:
        return None, "; ".join(gate.errors)
    method = ralph_afk.MERGE_FLAG[config["branching"]["afk_merge"]]
    merge = _run(["gh", "pr", "merge", str(pull_request["number"]), method,
                  "--match-head-commit", report["anchor"]], root)
    if merge.returncode:
        return None, ("pull request #%s could not be merged: %s"
                      % (pull_request["number"], merge.stdout.strip()))
    return pull_request, None


def finish(story, comments, report, config, root):
    """Act on a recorded Bench Report; return an exit code."""
    number = story["number"]
    if report["verdict"] == "fail":
        if not _execute(bench_fail_plan(story, report), root,
                        "could not send the Story back for rework"):
            return 1
        print("OK: #%s failed on the bench at %s and is back at state:ready"
              % (number, report["anchor"]))
        return 0
    if report["verdict"] == "needs-human":
        return _park(story, "These steps of the Bench Test Procedure need a person at "
                     "the hardware, at the bench anchor %s:\n\n%s\n\nDo them and "
                     "comment what you observed: the Bench Agent gets your comment and "
                     "goes on from there."
                     % (report["anchor"], steps_with(report, "needs-human", story)),
                     config, root)
    if report["verdict"] == "continuing":
        print("OK: the bench run of #%s goes on; its next check is due at %s"
              % (number, report["next_check"]))
        return 0
    note, branch = "", None
    _, parent = ralph_story._parse_parent(story.get("body") or "")
    if parent is None:
        pull_request, need = _orphan_merge(story, comments, report, config, root)
        if need is not None:
            return _park(story, "The bench passed at %s, but the Story was not merged: "
                         "%s. Settle that, or merge and close it yourself."
                         % (report["anchor"], need), config, root)
        note = " Merged pull request #%s." % pull_request["number"]
        branch = pull_request.get("headRefName")
    if not _execute([close_command(number, report, note)], root,
                    "could not close the Story"):
        return 1
    print("OK: #%s is bench-verified at %s and closed as Passing"
          % (number, report["anchor"]))
    if branch and _run(["git", "push", "origin", "--delete", branch], root).returncode:
        sys.stderr.write("note: could not delete the story branch %s\n" % branch)
    return 0


def refusals(story, config):
    """Why this Story is not a Bench Agent's to verify; [] when it is."""
    fields = ralph_story.validate_story(story).fields
    errors = []
    if (config.get("bench") or {}).get("verifier") != "agent":
        errors.append("bench/verifier: this project's bench is verified by a human")
    if (story.get("state") or "OPEN").upper() != "OPEN":
        errors.append("state: #%s is closed" % story["number"])
    if fields.get("type") != "hil" or fields.get("state") != "awaiting-bench":
        errors.append("labels: #%s is not a HIL Story at state:awaiting-bench"
                      % story["number"])
    if ralph_failure.NEEDS_HUMAN_LABEL in ralph_story._label_names(story):
        errors.append("labels: #%s is waiting on a human" % story["number"])
    if not procedure(story.get("body")):
        errors.append("body: #%s has no Bench Test Procedure" % story["number"])
    return errors


def _refuse(errors, code=2):
    sys.stderr.write("REFUSED: bench-story\n")
    for error in errors:
        sys.stderr.write("  - %s\n" % error)
    return code


def _bench_lost(root):
    """Why this Tick no longer holds the Bench Claim (#188); None while it does."""
    try:
        ralph_claim.fence_bench(root)
    except ralph_claim.ClaimLost as exc:
        return str(exc)
    return None


def bench_story(story, config, root):
    """Verify one Story on the bench; return an exit code (ralph_agent.EXIT_*)."""
    errors = refusals(story, config)
    if errors:
        return _refuse(errors)
    number = story["number"]
    text = procedure(story["body"])
    steps = step_count(text)
    if not steps:
        return _park(story, "The Bench Test Procedure has no list items, so a Bench "
                     "Report cannot be checked to cover every step. Write each step as "
                     "a list item, or verify the Story yourself.", config, root)
    comments = ralph_review_round.story_comments(number, root)
    found = bench_anchor(comments)
    if found is None:
        return _refuse(["anchor: #%s has no bench anchor comment" % number])
    anchor, pull = found
    earlier, later = recorded_reports(comments, anchor, text)
    if earlier:
        last = earlier[-1]
        # A `continuing` one is not due when another Slot recorded it after this
        # Tick selected the Story.
        if (last["verdict"] == "pass" or _pending_check(last, _now())
                or last["verdict"] != "continuing" and not acted_on(later)):
            return finish(story, comments, last, config, root)

    instructions = None
    path = config["bench"].get("instructions")
    if path:
        with open(os.path.expanduser(path)) as fh:
            instructions = fh.read()
    prompt = bench_prompt(story, anchor, instructions, earlier=earlier, later=later)
    errors = checkout_anchor(anchor, pull, root)
    if errors:
        return _refuse(errors)

    # Asked last: the machine may have slept since the Claim was taken, and
    # another Slot's Bench Agent may be on the bench now.
    lost = _bench_lost(root)
    if lost:
        return _refuse(["%s; no Bench Agent was launched; a later Tick runs it" % lost],
                       ralph_agent.EXIT_INFRASTRUCTURE_FAILURE)
    outcome, errors = ralph_agent.launch_role(config, "bench", prompt, story=story,
                                               cwd=root)
    if outcome is None:
        return _refuse(errors)
    event = ralph_usage.invocation_event(
        outcome.usage, role="bench", phase=ralph_usage.BENCH, model=outcome.model,
        provider=outcome.provider, story=number, head=anchor)
    ralph_usage.emit(event)
    ralph_ledger.record(number, event, cwd=root)
    if outcome.kind != ralph_agent.NORMAL:
        sys.stderr.write("FAILED: bench-story\n  - %s\n" % "\n  - ".join(
            ralph_agent.failure_report("bench agent", outcome)))
        return outcome.cli_exit
    validation = validate_report(
        ralph_review_round.extract_result(outcome.output), anchor, steps, now=_now())
    if not validation.ok:
        _refuse(validation.errors + ["no verdict was recorded; a later Tick runs it again"])
        sys.stderr.write("\n".join(ralph_agent.failure_report("bench agent", outcome)[1:])
                         + "\n")
        return ralph_agent.EXIT_INFRASTRUCTURE_FAILURE

    # A bench run can outlast a lease, so the Claim is asked for again before
    # anything is written (#139).
    ralph_claim.fence_mutation(number, root)
    lost = _bench_lost(root)
    if lost:
        # Another Slot may have driven the bench during this run, so what the
        # agent observed proves nothing (#188).
        return _refuse(["%s; no verdict was recorded; a later Tick runs it again" % lost],
                       ralph_agent.EXIT_INFRASTRUCTURE_FAILURE)
    model = outcome.model or "%s default" % outcome.provider
    if not _execute([["gh", "issue", "comment", str(number), "--body",
                      report_comment(validation.report, model, text)]], root,
                    "could not post the Bench Report"):
        return 1
    return finish(story, comments, dict(validation.report, model=model), config, root)


def _cmd_story(rest):
    if not 1 <= len(rest) <= 3 or rest[0].startswith("--"):
        sys.stderr.write("usage: ralph --bench-story STORY [CONFIG] [ROOT]\n")
        return 2
    config_path = rest[1] if len(rest) > 1 and rest[1] else ".ralph.yml"
    root = os.path.abspath(rest[2] if len(rest) > 2 and rest[2] else os.getcwd())
    validated = ralph_config.load_and_validate(config_path)
    if not validated.ok:
        sys.stderr.write("INVALID CONFIG: %s\n" % config_path)
        for error in validated.errors:
            sys.stderr.write("  - %s\n" % error)
        return 2
    try:
        if rest[0] == "-":
            story = json.load(sys.stdin)
        else:
            with open(rest[0]) as fh:
                story = json.load(fh)
        return bench_story(story, validated.config, root)
    except ralph_claim.ClaimLost as exc:
        sys.stderr.write("REFUSED: bench-story (%s; nothing was published)\n" % exc)
        return ralph_claim.EXIT_CLAIM_LOST
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: bench-story could not go on: %s\n" % exc)
        return 1


def main(argv):
    if argv and argv[0] == "story":
        return _cmd_story(argv[1:])
    sys.stderr.write("usage: ralph_bench.py story STORY [CONFIG] [ROOT]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
