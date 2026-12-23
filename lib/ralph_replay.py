"""Replay historical Stories to compare model pairings (#205).

An opt-in measurement an operator starts by hand. Each Replay Case pins a Story
to the commit it started from; a replay works or reviews it again, in throwaway
checkouts, with the Model Profiles the operator names.

Nothing live is reachable from here, by construction rather than by care:

  * A replay checkout is a new repository holding one pinned commit and its
    history. It has no remote, and never contains the later solution.
  * Agents get no GitHub credential, Claim, Slot or SSH agent (`isolated_env`).
  * The stages that publish (`run_round`, `respond_to_review`, the Token
    Ledger, model assignment and its alternation phase) are not called. Only
    the pure `conduct` halves are reused, with comments kept in memory.

The run directory is the whole result. `replay.json` is written before and
after every launch, so a run that was killed still says so, and the report is
always rendered from the files (`ralph --replay-report`).
"""
import datetime
import functools
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_agent  # noqa: E402
import ralph_alternation  # noqa: E402
import ralph_config  # noqa: E402
import ralph_models  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_context  # noqa: E402
import ralph_review_respond  # noqa: E402
import ralph_review_result  # noqa: E402
import ralph_review_round  # noqa: E402
import ralph_usage  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROMPT = os.path.join(REPO_ROOT, "prompts", "replay.v1.md")
CASE_SCHEMA = os.path.join(REPO_ROOT, "schema", "replay-case.schema.json")
VERSION = "ralph-replay/v1"

NOT_STARTED = "not-started"
INTERRUPTED = "interrupted"
COMPLETED = "completed"
EXHAUSTED = "exhausted"
INFRASTRUCTURE = "infrastructure-failure"
INVALID = "invalid-output"
INCOMPLETE = "incomplete"

_STATUS = {ralph_agent.SESSION_EXHAUSTED: EXHAUSTED,
           ralph_agent.INFRASTRUCTURE_FAILURE: INFRASTRUCTURE,
           ralph_review_round.INVALID_OUTPUT: INVALID}

DONE_SIGNAL = "RALPH-STORY-COMPLETE"
NEEDS_HUMAN = "RALPH-NEEDS-HUMAN:"
MAX_ITERATIONS = 5
CHECK_TIMEOUT = 1800
BRANCH = "replay"

# Added to the responder's prompt only, which otherwise tells it to push.
RESPOND_NOTE = """

---

## This is a replay

There is no remote and no GitHub here. Do not push; commit on the current
branch. Everything else above applies."""


# -- cases and selection ------------------------------------------------------

def load_case(path):
    """Read one Replay Case. Returns (case, errors)."""
    import jsonschema
    try:
        with open(path, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        with open(CASE_SCHEMA, encoding="utf-8") as fh:
            schema = json.load(fh)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return None, ["%s: %s" % (path, exc)]
    validator = jsonschema.Draft7Validator(
        schema, format_checker=jsonschema.FormatChecker())
    errors = ["%s: %s" % (path, ralph_config.format_error(e)) for e in sorted(
        validator.iter_errors(data), key=lambda e: [str(p) for p in e.absolute_path])]
    if errors:
        return None, errors
    data.setdefault("checks", [])
    data["story"]["labels"] = []
    return data, []


def resolve_pairing(config, text, index):
    """The (implementation, review) profiles *text* names for the *index*th case."""
    parts = text.split(":")
    alternate = len(parts) == 3 and parts[0] == "alternate"
    if not (alternate or len(parts) == 2) or not all(parts):
        return None, ["--pairing: %r is neither IMPL:REVIEW nor alternate:A:B" % text]
    resolved = ralph_models.resolve_roles(config, *parts[-2:])
    if not resolved.ok:
        return None, resolved.errors
    pair = (resolved.implementation, resolved.review)
    # The position in this replay, never the live alternation phase: reading
    # that would tie the result to the backlog, and advancing it would change it.
    return ralph_alternation.order_for(index, *pair) if alternate else pair, []


def _profile(profile):
    return {"key": profile.key, "provider": profile.provider, "model": profile.model}


# -- isolation ----------------------------------------------------------------

def isolated_env(env, gitconfig):
    """*env* without anything that reaches live state.

    The provider's own login stays: it lives under HOME, and without it nothing
    could be launched. PYTHONOPTIMIZE goes because it strips the assertions the
    checks score with, so a wrong solution would pass.
    """
    kept = {name: value for name, value in env.items()
            if not name.startswith(("RALPH_", "GIT_"))
            and name not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
                             "GITHUB_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK",
                             "DBUS_SESSION_BUS_ADDRESS", "PYTHONOPTIMIZE")}
    kept.update(GH_CONFIG_DIR=ralph_agent.credential_free_config_dir(),
                GIT_CONFIG_GLOBAL=gitconfig, GIT_CONFIG_NOSYSTEM="1",
                GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0")
    return kept


class Workspace:
    """The throwaway checkouts of one replay, outside every repository."""

    def __init__(self, source):
        self.source = source
        self.root = tempfile.mkdtemp(prefix="ralph-replay-work-")
        self.gitconfig = os.path.join(self.root, "gitconfig")
        with open(self.gitconfig, "w") as fh:
            fh.write("[user]\n\tname = Ralph Replay\n"
                     "\temail = replay@example.invalid\n"
                     "[init]\n\tdefaultBranch = main\n")
        self.count = 0

    def close(self):
        shutil.rmtree(self.root, True)

    def git(self, root, *args):
        proc = subprocess.run(("git",) + args, cwd=root, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT,
                              env=isolated_env(os.environ, self.gitconfig),
                              **ralph_review_context.TEXT)
        if proc.returncode:
            raise RuntimeError("git %s: %s" % (args[0], proc.stdout.strip()))
        return proc.stdout.strip()

    def checkout(self, commit, origin=None):
        """A fresh repository at *commit*, holding only it and its ancestors."""
        self.count += 1
        path = os.path.join(self.root, "checkout-%d" % self.count)
        os.mkdir(path)
        self.git(path, "init", "--quiet")
        self.fetch(path, origin or self.source, commit)
        self.git(path, "checkout", "--quiet", "-b", BRANCH, commit)
        return path

    def fetch(self, path, origin, what):
        self.git(path, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head",
                 origin, what)

    def run_agent(self, path, argv, prompt, env):
        return ralph_agent._run_process(
            argv, prompt, isolated_env(env, self.gitconfig), cwd=path)

    def score(self, case, commit, origin):
        """Run the case's checks on *commit*, each in a checkout of its own."""
        results = []
        for check in case["checks"]:
            path = self.checkout(commit, origin)
            if check.get("files"):
                self.fetch(path, self.source, case["reference"])
                self.git(path, "checkout", case["reference"], "--", *check["files"])
            results.append(dict(self._run_check(path, check["run"]), name=check["name"]))
            shutil.rmtree(path, True)
        return results

    def _run_check(self, path, command):
        # Its own session, so a timeout stops everything the check started.
        proc = subprocess.Popen(
            ["bash", "-c", command], cwd=path, start_new_session=True,
            env=isolated_env(os.environ, self.gitconfig), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **ralph_review_context.TEXT)
        try:
            output, _ = proc.communicate(timeout=CHECK_TIMEOUT)
            return {"met": proc.returncode == 0, "exit": proc.returncode,
                    "output": output[-2000:]}
        except subprocess.TimeoutExpired:
            return {"met": False, "exit": None,
                    "output": "stopped after %d seconds" % CHECK_TIMEOUT}
        finally:
            if proc.returncode is None:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.communicate()


def ensure_commits(source, commits):
    """Make the pinned commits present in *source*; return what is missing.

    A squash merge leaves a reviewed head on no branch, so a clone may lack it.
    Fetching it by id writes no ref.
    """
    missing = []
    for commit in commits:
        if ralph_review_context.run_git(["cat-file", "-e", commit + "^{commit}"],
                                        source).returncode == 0:
            continue
        got = ralph_review_context.run_git(
            ["fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--refmap=",
             "origin", commit], source)
        if got.returncode:
            missing.append("%s: not in this clone, and origin did not provide it" % commit)
    return missing


# -- the run directory --------------------------------------------------------

def write_json(path, data):
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(path + ".tmp", path)


def read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_patch(work, checkout, case, head, dest, confirmed):
    """Save base..head so that `--review-only --patch` can review it later."""
    os.makedirs(dest)
    work.git(checkout, "bundle", "create", "--quiet", os.path.join(dest, "patch.bundle"),
             "%s..%s" % (case["base"], BRANCH))
    write_json(os.path.join(dest, "patch.json"),
               {"case": case["story"]["number"], "base": case["base"], "head": head,
                "confirmed_findings": confirmed})


def open_patch(work, patch_dir):
    """A checkout holding the saved patch, to clone each reviewer's from."""
    patch = read_json(os.path.join(patch_dir, "patch.json"))
    path = work.checkout(patch["base"])
    work.fetch(path, os.path.abspath(os.path.join(patch_dir, "patch.bundle")), BRANCH)
    work.git(path, "reset", "--quiet", "--hard", patch["head"])
    return path, patch["head"]


class Replay:
    """One replay's record, saved after every change."""

    def __init__(self, out, mode, config, work):
        self.out, self.config, self.work = out, config, work
        self.data = {"version": VERSION, "mode": mode, "runs": [],
                     "started": datetime.datetime.now(datetime.timezone.utc)
                     .strftime("%Y-%m-%dT%H:%M:%SZ")}

    def save(self):
        write_json(os.path.join(self.out, "replay.json"), self.data)

    def plan(self, case, pairing, implementation, review):
        run = {"id": "run-%d" % (len(self.data["runs"]) + 1),
               "case": case["story"]["number"], "title": case["story"]["title"],
               "pairing": pairing,
               "implementation": implementation and _profile(implementation),
               "review": _profile(review), "status": NOT_STARTED, "detail": [],
               "patch": None, "rounds": [], "rework_rounds": 0, "usage": [],
               "checks": {"before_review": None, "after_review": None}}
        self.data["runs"].append(run)
        return run

    def perform(self, run, stage, *args):
        """Run one planned run; what it did not finish stays `interrupted`."""
        run["status"] = INTERRUPTED
        self.save()
        try:
            run["status"], run["detail"] = stage(run, *args)
        except (OSError, RuntimeError, ValueError) as exc:
            run["status"], run["detail"] = INFRASTRUCTURE, [str(exc)]
        self.save()

    def launch(self, run, role, phase, path, prompt, round_no=None, head=None):
        """Launch one fresh agent in *path*, accounted for before it starts."""
        profile = run[role]
        adapter = ralph_agent.PROVIDERS[profile["provider"]](
            profile["model"], role=role,
            handoff_tokens=(self.config.get("limits") or {}).get("handoff_context_tokens"))

        def event(usage):
            return ralph_usage.invocation_event(
                usage, role=role, phase=phase, model=profile["model"],
                provider=profile["provider"], story=run["case"], round_no=round_no,
                head=head, run=run["id"])

        run["usage"].append(event(ralph_usage.normalize(profile["provider"], None)))
        self.save()
        outcome = adapter.launch(prompt, run=functools.partial(self.work.run_agent, path))
        run["usage"][-1] = event(outcome.usage)
        self.save()
        return outcome

    # -- stages ---------------------------------------------------------------

    def review(self, run, case, repo, head, round_no, comments, reviews):
        """One review of *head* in a fresh checkout; returns (review, status, detail)."""
        pull_request = {"number": case["story"]["number"], "state": "OPEN",
                        "body": ralph_review.MANAGED_PR_MARKER,
                        "baseRefOid": case["base"], "headRefOid": head,
                        "reviews": reviews, "comments": []}
        context, diff = ralph_review_context.bundle_for(
            case["story"], pull_request, round_no, repo, comments=comments,
            config=self.config)
        if not context.ok:
            return None, INFRASTRUCTURE, context.errors
        digest = hashlib.sha256(context.text.encode("utf-8", "replace")).hexdigest()
        with open(os.path.join(self.out, "evidence-%s.md" % digest[:16]), "w",
                  **ralph_review_context.TEXT) as fh:
            fh.write(context.text)
        entry = {"round": round_no, "head": head, "evidence_sha256": digest,
                 "verdict": None, "findings": None}
        run["rounds"].append(entry)
        path = self.work.checkout(head, repo)

        def launch(prompt):
            return self.launch(run, "review", ralph_usage.REVIEW, path, prompt,
                               round_no, head), []

        result = ralph_review_round.conduct(
            case["story"], pull_request, context.text, launch, lambda *_: (True, []),
            changed=ralph_review_result.changed_lines(diff), comments=comments)
        shutil.rmtree(path, True)
        if not result.ok:
            return None, _STATUS.get(result.kind, INCOMPLETE), result.errors
        entry.update(verdict=result.review["verdict"], findings=result.review["findings"])
        return result.review, COMPLETED, []

    def review_only(self, run, case, patch_dir):
        repo, head = open_patch(self.work, patch_dir)
        _review, status, detail = self.review(run, case, repo, head, 1, [], [])
        return status, detail

    def full(self, run, case):
        repo = self.work.checkout(case["base"])
        checkout = ralph_review_respond.Checkout(repo, BRANCH)
        status, detail = self.implement(run, case, repo)
        if status not in (COMPLETED, INCOMPLETE):
            return status, detail
        head = checkout.head()
        if head == case["base"] or not checkout.is_ancestor(case["base"], head):
            return INCOMPLETE, detail + ["no commits were appended to the base"]
        run["patch"] = os.path.join("patches", run["id"])
        save_patch(self.work, repo, case, head, os.path.join(self.out, run["patch"]), None)
        run["checks"]["before_review"] = self.work.score(case, head, repo)
        self.save()
        if status != COMPLETED:
            return status, detail
        status, detail = self.negotiate(run, case, repo, checkout)
        if status == COMPLETED:
            run["checks"]["after_review"] = self.work.score(case, checkout.head(), repo)
        return status, detail

    def implement(self, run, case, repo):
        with open(PROMPT, encoding="utf-8") as fh:
            instructions = fh.read().rstrip()
        prompt = "%s\n\n---\n\n# Story #%s: %s\n\n%s" % (
            instructions, case["story"]["number"], case["story"]["title"],
            case["story"]["body"])
        handoff = ""
        for _ in range(self.data["max_iterations"]):
            outcome = self.launch(run, "implementation", ralph_usage.IMPLEMENTATION,
                                  repo, prompt + handoff)
            if outcome.kind != ralph_agent.NORMAL:
                return _STATUS[outcome.kind], ralph_agent.failure_report(
                    "implementation agent", outcome)
            lines = [line.strip() for line in outcome.output.splitlines()]
            if DONE_SIGNAL in lines:
                return COMPLETED, []
            asked = [line for line in lines if line.startswith(NEEDS_HUMAN)]
            if asked:
                return INCOMPLETE, asked
            handoff = ("\n\n---\n\n# Handoff from the previous Iteration\n\n"
                       + outcome.output[-20000:])
        return INCOMPLETE, ["no done-signal after %d Iterations"
                            % self.data["max_iterations"]]

    def negotiate(self, run, case, repo, checkout):
        """Review and rework up to `review.max_rounds`, as the Loop would."""
        comments, reviews = [], []
        max_rounds = (self.config.get("review") or {}).get("max_rounds", 3)
        for round_no in range(1, max_rounds + 1):
            head = checkout.head()
            review, status, detail = self.review(run, case, repo, head, round_no,
                                                 comments, reviews)
            if review is None:
                return status, detail
            comments.append(ralph_review.result_record(review))
            reviews.append({"author": "ralph", "body": "%s\n\n%s" % (
                ralph_review.review_marker(head), review["summary"])})
            if review["verdict"] != "request_changes":
                return COMPLETED, []
            if round_no == max_rounds:
                return COMPLETED, ["still disputed after round %d; the Loop would ask "
                                   "a human" % round_no]
            answer = self.respond(run, case, repo, checkout, review, comments, reviews)
            if not answer.ok:
                return _STATUS.get(answer.kind, INCOMPLETE), answer.errors
            comments.append(ralph_review.response_record(answer.response))
            run["rework_rounds"] += 1
            self.save()

    def respond(self, run, case, repo, checkout, review, comments, reviews):
        head = review["head"]
        pull_request = {"number": case["story"]["number"], "state": "OPEN",
                        "body": ralph_review.MANAGED_PR_MARKER,
                        "baseRefOid": case["base"], "headRefOid": head,
                        "reviews": reviews, "comments": []}
        context, _diff = ralph_review_context.bundle_for(
            case["story"], pull_request, review["round"], repo, comments=comments,
            for_role="implementation", config=self.config)
        if not context.ok:
            raise RuntimeError("; ".join(context.errors))

        def launch(prompt):
            return self.launch(run, "implementation", ralph_usage.RESPONSE, repo,
                               prompt + RESPOND_NOTE, review["round"], head), []

        return ralph_review_respond.conduct(
            case["story"], pull_request, review, context.text, launch,
            lambda *_: (True, []), checkout)


# -- scoring and the report ---------------------------------------------------

def score_findings(confirmed, raised):
    """Which confirmed findings the raised ones caught.

    A raised finding that matches none is `unconfirmed`, not wrong: a human
    has not judged it yet.
    """
    def matches(known, finding):
        location = (finding.get("location") or {}).get("path")
        text = "\n".join(str(finding.get(key) or "") for key in
                         ("claim", "evidence", "requirement", "verification"))
        path = known.get("path")
        return ((not path or path == location or path in text)
                and all(re.search(p, text, re.IGNORECASE | re.DOTALL)
                        for p in known["match"]))

    caught = [k["id"] for k in confirmed if any(matches(k, f) for f in raised)]
    return {"caught": caught,
            "missed": [k["id"] for k in confirmed if k["id"] not in caught],
            "unconfirmed": [f["id"] for f in raised
                            if not any(matches(k, f) for k in confirmed)]}


def score_runs(data, out):
    """Fill in each run's `findings` from its patch's confirmed findings."""
    for run in data["runs"]:
        first = run["rounds"][0] if run["rounds"] else {}
        confirmed = None
        if run["patch"] and first.get("findings") is not None:
            confirmed = read_json(os.path.join(out, run["patch"], "patch.json")).get(
                "confirmed_findings")
        # Round one only: later rounds judge a reworked patch.
        run["findings"] = (None if confirmed is None
                           else score_findings(confirmed, first["findings"]))


def usage_rows(events, key):
    """Sum usage per *key*. One missing reading makes a sum unavailable."""
    groups = {}
    for event in events:
        groups.setdefault(key(event), []).append(event["usage"])
    rows = []
    for name, usages in groups.items():
        cells = []
        for category in ralph_usage.CATEGORIES:
            known = [u[category] for u in usages if u.get(category) is not None]
            if len(known) == len(usages):
                cells.append(str(sum(known)))
            elif known:
                cells.append("unavailable (%d of %d reported: %d)"
                             % (len(known), len(usages), sum(known)))
            else:
                cells.append("unavailable")
        rows.append(list(name) + [len(usages)] + cells)
    return rows


def _table(header, rows):
    def cell(value):
        return " ".join(str(value).split()).replace("|", "\\|")
    lines = ["| %s |" % " | ".join(header), "|%s" % ("---|" * len(header))]
    return lines + ["| %s |" % " | ".join(cell(v) for v in row) for row in rows]


def _checks(results):
    if results is None:
        return "not scored"
    if not results:
        return "no checks"
    failed = [r["name"] for r in results if not r["met"]]
    return "%d/%d met%s" % (len(results) - len(failed), len(results),
                            failed and " (not met: %s)" % ", ".join(failed) or "")


def render_report(data):
    runs = data["runs"]
    unfinished = [r for r in runs if r["status"] != COMPLETED]
    lines = ["# Ralph replay report", "",
             "Mode: %s. Started: %s. Runs: %d, of which %d did not complete."
             % (data["mode"], data["started"], len(runs), len(unfinished)), "",
             "## Runs", ""]
    rows = []
    for run in runs:
        found = run["findings"]
        rounds = run["rounds"]
        rows.append([
            run["id"], "#%s" % run["case"], run["pairing"],
            run["implementation"]["model"] if run["implementation"] else "saved patch",
            run["review"]["model"], run["status"],
            _checks(run["checks"]["before_review"]) if run["implementation"] else "n/a",
            _checks(run["checks"]["after_review"]) if run["implementation"] else "n/a",
            (rounds[-1]["verdict"] or "none") if rounds else "none",
            ", ".join(found["caught"]) or "none" if found else "not scored",
            ", ".join(found["missed"]) or "none" if found else "not scored",
            run["rework_rounds"] if run["implementation"] else "n/a"])
    lines += _table(["Run", "Story", "Pairing", "Implementation", "Review", "Status",
                     "Checks before review", "Checks after review", "Last verdict",
                     "Confirmed caught", "Confirmed missed", "Rework rounds"], rows)
    if unfinished:
        lines += ["", "## Runs that did not complete", "",
                  "They stay in the comparison: do not read a missing result as a "
                  "good or a bad one.", ""]
        for run in unfinished:
            lines.append("- %s (#%s, %s): **%s**" % (run["id"], run["case"],
                                                     run["pairing"], run["status"]))
            lines += ["    " + line for text in run["detail"] for line in text.splitlines()]
    disputed = [r for r in runs if r["status"] == COMPLETED and r["detail"]]
    if disputed:
        lines += ["", "## Completed without an approval", ""]
        lines += ["- %s: %s" % (run["id"], "; ".join(run["detail"])) for run in disputed]
    lines += ["", "## Findings raised in round one", "",
              "Findings are matched to confirmed ones by path and wording. Judge the "
              "unconfirmed ones by hand: add those that hold to `confirmed_findings` in "
              "the run's `patch.json`, then run `ralph --replay-report` again.", ""]
    rows = []
    for run in runs:
        for finding in (run["rounds"][0]["findings"] or []) if run["rounds"] else []:
            verdict = "not scored"
            if run["findings"]:
                verdict = ("unconfirmed" if finding["id"] in run["findings"]["unconfirmed"]
                           else "confirmed")
            rows.append([run["id"], run["review"]["model"], finding["id"],
                         "yes" if finding["blocking"] else "no", verdict, finding["claim"]])
    lines += _table(["Run", "Review model", "Finding", "Blocking", "Judgement", "Claim"],
                    rows) if rows else ["None."]
    lines += ["", "## Provider-reported token usage", "",
              "Token counts as each provider reported them. `unavailable` means no "
              "reading, never zero. Cached input is part of input, and reasoning is part "
              "of output.", ""]
    pairings = {run["id"]: run["pairing"] for run in runs}
    events = [event for run in runs for event in run["usage"]]
    counts = ["Invocations", "Input", "Cached input", "Reasoning", "Output", "Total"]
    lines += _table(["Pairing", "Role", "Model"] + counts, usage_rows(
        events, lambda e: (pairings[e["run"]], e["role"], e["model"])))
    lines += ["", "Per run:", ""]
    lines += _table(["Run", "Role", "Model"] + counts, usage_rows(
        events, lambda e: (e["run"], e["role"], e["model"])))
    lines += ["", "## Subscription credits", "",
              "Not reported. No provider states the subscription credits an invocation "
              "used, and the token counts above are not credits: do not convert or "
              "compare them across providers as if they were.", ""]
    return "\n".join(lines)


def write_report(out):
    data = read_json(os.path.join(out, "replay.json"))
    score_runs(data, out)
    write_json(os.path.join(out, "replay.json"), data)
    text = render_report(data)
    with open(os.path.join(out, "report.md"), "w", encoding="utf-8") as fh:
        fh.write(text)
    return text


# -- the CLI ------------------------------------------------------------------

class Refused(Exception):
    def __init__(self, *errors):
        super().__init__("; ".join(errors))
        self.errors = errors


def _parse(rest):
    options = {"cases": [], "--pairing": [], "--review": [], "--patch": [],
               "--out": None, "--config": ".ralph.yml", "--max-iterations": None,
               "--review-only": False, "--check-cases": False}
    rest = list(rest)
    while rest:
        arg = rest.pop(0)
        if not arg.startswith("--"):
            options["cases"].append(arg)
        elif arg not in options:
            raise Refused("unknown option: %s" % arg)
        elif isinstance(options[arg], bool):
            options[arg] = True
        elif not rest:
            raise Refused("%s requires a value" % arg)
        elif isinstance(options[arg], list):
            options[arg].append(rest.pop(0))
        else:
            options[arg] = rest.pop(0)
    if not options["cases"]:
        raise Refused("name at least one CASE (a file, or a Story number under "
                      "replay/cases)")
    limit = options["--max-iterations"]
    if limit is not None and not (limit.isdigit() and int(limit)):
        raise Refused("--max-iterations: must be a positive integer")
    review_only, fixed = options["--review-only"], options["--check-cases"]
    if not fixed and review_only and not (options["--review"] and options["--patch"]):
        raise Refused("--review-only needs --patch and at least one --review")
    if not fixed and review_only and (options["--pairing"] or limit):
        raise Refused("--pairing and --max-iterations do not apply to --review-only")
    if not fixed and not review_only and (options["--review"] or options["--patch"]):
        raise Refused("--review and --patch apply to --review-only")
    if not fixed and not review_only and not options["--pairing"]:
        raise Refused("name at least one --pairing (IMPL:REVIEW or alternate:A:B)")
    return options


def _load_cases(names, source):
    cases, errors = [], []
    for name in names:
        path = (os.path.join(source, "replay", "cases", name + ".yml")
                if name.isdigit() else name)
        case, problems = load_case(path)
        errors += problems
        if case:
            cases.append(case)
    numbers = [case["story"]["number"] for case in cases]
    if len(set(numbers)) != len(numbers):
        errors.append("the same Story is named twice")
    if errors:
        raise Refused(*errors)
    return cases


def _patches(cases, given):
    """{case number: saved patch directory, or None for the reviewed head}."""
    chosen = {}
    for patch in given:
        if patch == "reviewed":
            for case in cases:
                if case.get("reviewed"):
                    chosen.setdefault(case["story"]["number"], None)
            continue
        try:
            saved = read_json(os.path.join(patch, "patch.json"))
            number, base = saved["case"], saved["base"]
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise Refused("--patch: %s is not a saved patch (%s)" % (patch, exc))
        if [c for c in cases if c["story"]["number"] == number and c["base"] != base]:
            raise Refused("--patch: %s has another base than case #%s" % (patch, number))
        if chosen.get(number):
            raise Refused("--patch: two saved patches for case #%s" % number)
        chosen[number] = os.path.abspath(patch)
    missing = ["case #%s: no --patch covers it (`reviewed` needs a reviewed head in "
               "the case)" % c["story"]["number"]
               for c in cases if c["story"]["number"] not in chosen]
    if missing:
        raise Refused(*missing)
    return chosen


def _out_dir(given, source):
    if given is None:
        return tempfile.mkdtemp(prefix="ralph-replay-")
    out = os.path.realpath(given)
    if os.path.commonpath([out, os.path.realpath(source)]) == os.path.realpath(source):
        raise Refused("--out: must be outside the repository being replayed")
    if os.path.isdir(out) and os.listdir(out):
        raise Refused("--out: %s is not empty" % out)
    os.makedirs(out, exist_ok=True)
    return out


def check_cases(cases, work):
    """Prove each case's checks tell the base from the reference."""
    errors = []
    for case in cases:
        label = "case #%s" % case["story"]["number"]
        if not case["checks"]:
            errors.append("%s: has no checks" % label)
        for commit, wanted, problem in (
                (case["base"], False, "already met at the base"),
                (case["reference"], True, "not met at the reference")):
            for result in work.score(case, commit, None):
                if result["met"] != wanted:
                    errors.append("%s: %s: %s\n%s" % (label, result["name"], problem,
                                                      result["output"]))
    return errors


def replay(rest):
    options = _parse(rest)
    source = ralph_review_context.read_git(
        ["rev-parse", "--show-toplevel"], os.getcwd()).decode().strip()
    cases = _load_cases(options["cases"], source)
    if options["--check-cases"]:
        work = Workspace(source)
        try:
            missing = ensure_commits(source, [c[k] for c in cases
                                              for k in ("base", "reference")])
            if missing:
                raise Refused(*missing)
            errors = check_cases(cases, work)
        finally:
            work.close()
        for error in errors:
            print("FAILED: %s" % error)
        if not errors:
            print("OK: every check fails at its base and passes at its reference")
        return 1 if errors else 0

    validated = ralph_config.load_and_validate(options["--config"])
    if not validated.ok:
        raise Refused(*["%s: %s" % (options["--config"], e) for e in validated.errors])
    config = validated.config
    review_only = options["--review-only"]

    # Everything that can be refused is refused before a directory or a launch.
    planned, patches = [], {}
    if review_only:
        patches = _patches(cases, options["--patch"])
        catalog = ralph_models.profiles(config)
        unknown = [key for key in options["--review"] if key not in catalog]
        if unknown:
            raise Refused("--review: unknown profile key %s (catalog: %s)"
                          % (", ".join(unknown), ", ".join(sorted(catalog))))
        planned = [(case, "review by " + key, None, catalog[key])
                   for case in cases for key in options["--review"]]
    else:
        for index, case in enumerate(cases):
            for text in options["--pairing"]:
                pair, errors = resolve_pairing(config, text, index)
                if errors:
                    raise Refused(*errors)
                planned.append((case, text) + tuple(pair))
    commits = [case[k] for case in cases for k in ("base", "reference")]
    commits += [case["reviewed"]["head"] for case in cases
                if patches.get(case["story"]["number"], "") is None]
    missing = ensure_commits(source, commits)
    if missing:
        raise Refused(*missing)
    out = _out_dir(options["--out"], source)

    work = Workspace(source)
    try:
        state = Replay(out, "review-only" if review_only else "full", config, work)
        state.data["max_iterations"] = int(options["--max-iterations"] or MAX_ITERATIONS)
        runs = [(state.plan(*plan), plan[0]) for plan in planned]
        state.save()
        sys.stderr.write("ralph: replaying into %s\n" % out)
        for case in cases if review_only else []:
            number = case["story"]["number"]
            dest = os.path.join("patches", "case-%d" % number)
            if patches[number]:
                shutil.copytree(patches[number], os.path.join(out, dest))
            else:
                reviewed = case["reviewed"]
                save_patch(work, work.checkout(reviewed["head"]), case, reviewed["head"],
                           os.path.join(out, dest), reviewed["confirmed_findings"])
            for run, owner in runs:
                if owner is case:
                    run["patch"] = dest
            state.save()
        for run, case in runs:
            if review_only:
                state.perform(run, state.review_only, case,
                              os.path.join(out, run["patch"]))
            else:
                state.perform(run, state.full, case)
            sys.stderr.write("ralph: %s (#%s, %s): %s\n" % (
                run["id"], run["case"], run["pairing"], run["status"]))
    finally:
        work.close()
        if os.path.exists(os.path.join(out, "replay.json")):
            print(write_report(out))
            print("Run directory: %s" % out)
    return 0 if all(run["status"] == COMPLETED for run, _ in runs) else 1


def main(argv):
    mode, rest = (argv[0], argv[1:]) if argv else (None, [])
    try:
        if mode == "replay":
            return replay(rest)
        if mode == "report" and len(rest) == 1:
            print(write_report(rest[0]))
            return 0
    except Refused as exc:
        sys.stderr.write("REFUSED: replay\n")
        for error in exc.errors:
            sys.stderr.write("  - %s\n" % error)
        return 2
    except (OSError, RuntimeError, ValueError) as exc:
        sys.stderr.write("ralph: replay failed: %s\n" % exc)
        return 2
    except KeyboardInterrupt:
        sys.stderr.write("ralph: replay interrupted\n")
        return 130
    sys.stderr.write("usage: ralph --replay CASE... --pairing IMPL:REVIEW ...\n"
                     "       ralph --replay-report RUN_DIR\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
