"""Promote locally green implementation work into model review (#49).

This is intentionally separate from final AFK/HIL completion.  Both Story
types first push their own working branch, create (or update) their own marked
pull request, and enter ``state:in-review``.  Nothing here merges, closes, or
moves a HIL Story to awaiting-bench.

Each Story owns exactly one pull request (#71, PRD #69).  Only the base
differs: an Orphan Story's targets the configured base branch, a Feature
Story's targets its Feature integration branch, which is created off the base
branch the first time one of that Feature's Stories opens a pull request -- so
a Feature costs nothing until its first Story starts.
"""
import json
import os
import posixpath
import re
import subprocess
import sys
from collections import namedtuple
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_config  # noqa: E402
import ralph_iterate  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_criteria  # noqa: E402
import ralph_story  # noqa: E402

IN_PROGRESS_LABEL = "state:in-progress"
IN_REVIEW_LABEL = "state:in-review"
DEFAULT_BASE = ralph_iterate.DEFAULT_BASE


class Plan:
    def __init__(self, ok, errors, commands, base=None, branch=None,
                 pr_number=None, updated=False, feature=None,
                 created_feature=False):
        self.ok = ok
        self.errors = errors
        self.commands = commands
        # What the pull request targets, which is the Feature integration
        # branch for a Feature Story and the configured base branch otherwise.
        self.base = base
        self.branch = branch
        self.pr_number = pr_number
        self.updated = updated
        self.feature = feature
        self.created_feature = created_feature


# The files a Story committed under its Evidence folder (#194): `files` are
# repository-relative paths as of commit `head`, `repository_url` the web address
# they are linked at.
Evidence = namedtuple("Evidence", "folder files head repository_url")

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg")
# GitHub refuses a body over 65,536 characters, which would strand the Story.
# The Criteria Mapping's own limit takes the rest.
EVIDENCE_LIMIT = 40000


def _evidence_section(evidence):
    """Show each image inline and link every other file, pinned to the head.

    The links go through `blob/<sha>`, with `?raw=true` for an image: GitHub
    serves those under the reader's own session, so they also work in a private
    repository, and the commit keeps them valid after the branch is deleted.
    """
    def url(view, path):
        return "%s/%s/%s/%s" % (evidence.repository_url, view, evidence.head,
                                quote(path, errors="surrogateescape"))

    lines, size = [], 0
    images_last = sorted(evidence.files,
                         key=lambda p: p.lower().endswith(IMAGE_SUFFIXES))
    for index, path in enumerate(images_last):
        name = re.sub(r"([\\`*_\[\]<>#@!|~&])", r"\\\1",
                      " ".join(posixpath.relpath(path, evidence.folder).split()))
        name = name.encode("utf-8", "replace").decode("utf-8")
        if path.lower().endswith(IMAGE_SUFFIXES):
            line = "\n![%s](%s?raw=true)" % (name, url("blob", path))
        else:
            line = "- [%s](%s)" % (name, url("blob", path))
        size += len(line) + 1
        if size > EVIDENCE_LIMIT:
            lines.append("\n%d more in [the Evidence folder](%s)"
                         % (len(images_last) - index, url("tree", evidence.folder)))
            break
        lines.append(line)
    return "\n\n## Evidence\n\n" + "\n".join(lines).lstrip("\n")


def pull_request_body(number, evidence=None, mapping=""):
    """The durable, machine-detectable body for a Ralph-managed Story PR."""
    body = (ralph_review.MANAGED_PR_MARKER + "\n\n"
            + "Refs #%s\n\n"
            + "Implementation is locally green; awaiting Ralph model review."
            ) % number
    body += ralph_review_criteria.section(mapping)
    if evidence and evidence.files:
        body += _evidence_section(evidence)
    return body


def implementation_green_plan(
        story, base=DEFAULT_BASE,
        branch_pattern=ralph_iterate.DEFAULT_BRANCH_PATTERN, prd=None,
        feature_pattern=ralph_iterate.DEFAULT_FEATURE_PATTERN,
        existing_pr=None, feature_exists=True, commits_ahead=None,
        evidence=None, mapping=""):
    """Return the ordered push/PR/state plan for locally green work.

    ``existing_pr`` must be an already-open, marked PR for the resolved head.
    Supplying an unmarked PR is refused: it is outside the automated-review
    opt-in boundary.  ``feature_exists`` says whether the Story's Feature
    integration branch is already on the remote; when it is not, the plan
    creates it off the base branch first, because the pull request has nowhere
    to target until it exists.  ``commits_ahead`` is how many commits the
    local Story branch has that its target does not (None when unknown); zero
    is refused, because a done-signal over an empty branch is not work to
    review (#98 -- and since #121 the tick creates the branch before the
    iteration, so its mere existence proves nothing).  ``evidence`` is what the
    Story committed under its Evidence folder, shown in the pull request's body,
    and ``mapping`` its rendered Criteria Mapping (#206), shown there too.
    The function is pure;
    live PR and branch discovery belong to the CLI wrapper.
    """
    errors = []

    validation = ralph_story.validate_story(story)
    fields = validation.fields
    if fields.get("type") not in ("afk", "hil"):
        errors.append("type: implementation-green requires type:afk or type:hil")
    if fields.get("state") not in ("in-progress", "in-review"):
        errors.append(
            "state: implementation-green requires state:in-progress or "
            "state:in-review (got %s)" % (fields.get("state") or "none"))

    branch, topology = None, None
    try:
        topology = ralph_iterate.resolve_topology(
            story, prd=prd, base=base, branch_pattern=branch_pattern,
            feature_pattern=feature_pattern)
        branch = topology.branch
    except ValueError as exc:
        errors.append("branch: %s" % exc)

    if existing_pr is not None and not ralph_review.is_managed_pr(existing_pr):
        errors.append(
            "pull_request: open PR #%s is not Ralph-managed; refusing automated review"
            % existing_pr.get("number", "?"))

    if commits_ahead == 0 and topology is not None:
        errors.append(
            "branch: %s has no commits ahead of %s; there is nothing to review"
            % (branch, topology.base))

    if errors:
        return Plan(False, errors, [], base=base, branch=branch)

    number = story["number"]
    title = story.get("title") or ("Story #%s" % number)
    body = pull_request_body(number, evidence, mapping)
    target = topology.base
    commands = []
    created_feature = topology.feature is not None and not feature_exists
    if created_feature:
        # Lazily, and off the base branch as it stands on the remote: a Feature
        # costs nothing until one of its Stories is first green.
        commands.append(["git", "fetch", "origin", base])
        commands.append(["git", "push", "origin",
                         "origin/%s:refs/heads/%s" % (base, topology.feature)])
    # The agent may have implemented the Story in another worktree while the
    # orchestration checkout stayed on an unrelated, parked branch. HEAD is
    # therefore not evidence of which commit belongs to this Story. Fully
    # qualify both refs; a missing local Story branch must fail, never fall
    # back to the orchestration checkout or change its upstream.
    commands.append(["git", "push", "origin",
                     "refs/heads/%s:refs/heads/%s" % (branch, branch)])
    if existing_pr is None:
        commands.append([
            "gh", "pr", "create", "--base", target, "--head", branch,
            "--title", title, "--body", body,
        ])
    else:
        commands.append([
            "gh", "pr", "edit", str(existing_pr["number"]),
            "--title", title, "--body", body,
        ])
    if fields.get("state") != "in-review":
        commands.append([
            "gh", "issue", "edit", str(number),
            "--add-label", IN_REVIEW_LABEL,
            "--remove-label", IN_PROGRESS_LABEL,
        ])
    return Plan(True, [], commands, base=target, branch=branch,
                pr_number=(existing_pr or {}).get("number"),
                updated=existing_pr is not None,
                feature=topology.feature, created_feature=created_feature)


class CommandResult:
    def __init__(self, args, returncode, output):
        self.args = args
        self.returncode = returncode
        self.output = output
        self.ok = returncode == 0


class RunResult:
    def __init__(self, steps):
        self.steps = steps
        self.failed = next((step for step in steps if not step.ok), None)
        self.ok = self.failed is None


def run_plan(commands, cwd=None):
    results = []
    for args in commands:
        proc = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True)
        results.append(CommandResult(args, proc.returncode, proc.stdout))
        if proc.returncode != 0:
            break
    return RunResult(results)


def count_commits_ahead(branch, targets, cwd=None):
    """Commits on the local ``branch`` that ``origin/<target>`` lacks.

    ``targets`` is tried in order (the pull request's base, then the base
    branch a not-yet-created Feature branch will be cut from).  Returns None
    when no target resolves or git cannot answer -- unknown is never zero.
    """
    for target in targets:
        proc = subprocess.run(
            ["git", "rev-list", "--count",
             "refs/remotes/origin/%s..refs/heads/%s" % (target, branch)],
            cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
        if proc.returncode == 0 and proc.stdout.strip().isdigit():
            return int(proc.stdout.strip())
    return None


def _read(args, cwd):
    """The command's output; raises ValueError naming what failed."""
    proc = subprocess.run(args, cwd=cwd, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, encoding="utf-8",
                          errors="surrogateescape")
    if proc.returncode != 0:
        raise ValueError("%s: %s" % (" ".join(args[:3]), proc.stderr.strip()))
    return proc.stdout


def _repository_url(cwd=None):
    out = _read(["gh", "repo", "view", "--json", "url"], cwd)
    try:
        return json.loads(out)["url"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("invalid gh repo view JSON: %s" % exc)


def collect_evidence(branch, pattern, number, cwd=None,
                     repository_url=_repository_url):
    """What the Story committed under its Evidence folder, or None.

    Read from the local Story branch that is about to be pushed, never from the
    checkout, which may be parked on another branch.  Raises ValueError when git
    or GitHub cannot answer: evidence is never dropped silently.
    """
    folder = posixpath.normpath(pattern.replace("{issue}", str(number)))
    ref = "refs/heads/%s" % branch
    # The Criteria Mapping has a section of its own.
    mapping = ralph_review_criteria.mapping_path(pattern, number)
    files = [path for path in _read(
        ["git", "ls-tree", "-r", "-z", "--name-only", "--full-tree", ref, "--",
         folder + "/"], cwd).split("\0") if path and path != mapping]
    if not files:
        return None
    head = _read(["git", "rev-parse", "--verify", ref], cwd).strip()
    return Evidence(folder, files, head, repository_url(cwd))


def open_pull_requests(branch, cwd=None):
    """Read open PRs for a head branch; return ``(prs, error)``."""
    proc = subprocess.run(
        ["gh", "pr", "list", "--state", "open", "--head", branch,
         "--json", "number,body"],
        cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if proc.returncode != 0:
        return None, proc.stdout.strip() or "gh pr list failed"
    try:
        prs = json.loads(proc.stdout or "[]")
    except ValueError as exc:
        return None, "invalid gh pr list JSON: %s" % exc
    if not isinstance(prs, list):
        return None, "gh pr list returned a non-list result"
    return prs, None


def remote_branch_exists(branch, cwd=None):
    """Is *branch* already a head on origin?

    Read from the remote rather than the checkout: the Feature branch is
    created by whichever Story of the Feature is green first, which may well
    have been a different tick on a different machine.
    """
    proc = subprocess.run(
        ["git", "ls-remote", "--exit-code", "--heads", "origin", branch],
        cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return proc.returncode == 0


def _load(path):
    if path == "-":
        return json.load(sys.stdin)
    with open(path) as fh:
        return json.load(fh)


def _cmd_green(rest):
    if not rest or not rest[0]:
        sys.stderr.write("ralph: --implementation-green requires a STORY path (or -)\n")
        return 2
    story_path = rest[0]
    config_path = rest[1] if len(rest) > 1 and rest[1] else ".ralph.yml"
    prd_path = rest[2] if len(rest) > 2 and rest[2] else None
    result = ralph_config.load_and_validate(config_path)
    if not result.ok:
        sys.stderr.write("INVALID CONFIG: %s\n" % config_path)
        for error in result.errors:
            sys.stderr.write("  - %s\n" % error)
        return 2
    try:
        story = _load(story_path)
        prd = _load(prd_path) if prd_path else None
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read story: %s\n" % exc)
        return 2

    branching = result.config["branching"]
    # Resolve once without an existing PR so discovery uses exactly the same
    # canonical branch as the eventual action plan.
    preview = implementation_green_plan(
        story, base=branching["base"],
        branch_pattern=branching["branch_pattern"], prd=prd,
        feature_pattern=branching["feature_pattern"])
    if not preview.ok:
        plan = preview
    else:
        prs, error = open_pull_requests(preview.branch, cwd=os.getcwd())
        if error:
            sys.stderr.write("FAILED: implementation-green PR discovery: %s\n" % error)
            return 1
        if len(prs) > 1:
            sys.stderr.write(
                "REFUSED: implementation-green\n  - pull_request: multiple open PRs for %s\n"
                % preview.branch)
            return 2
        existing = prs[0] if prs else None
        feature_exists = (
            preview.feature is None
            or remote_branch_exists(preview.feature, cwd=os.getcwd()))
        ahead = count_commits_ahead(
            preview.branch, [preview.base, branching["base"]], cwd=os.getcwd())
        try:
            evidence = collect_evidence(
                preview.branch, result.config["evidence"]["folder"],
                story["number"], cwd=os.getcwd())
            mapping = ralph_review_criteria.collect(
                story, "refs/heads/%s" % preview.branch,
                result.config["evidence"]["folder"],
                lambda args: _read(["git"] + args, os.getcwd()),
                lambda: _repository_url(os.getcwd()))
        except ValueError as exc:
            sys.stderr.write("FAILED: implementation-green evidence: %s\n" % exc)
            return 1
        plan = implementation_green_plan(
            story, base=branching["base"],
            branch_pattern=branching["branch_pattern"], prd=prd,
            feature_pattern=branching["feature_pattern"],
            existing_pr=existing, feature_exists=feature_exists,
            commits_ahead=ahead, evidence=evidence, mapping=mapping)

    if not plan.ok:
        sys.stderr.write("REFUSED: implementation-green\n")
        for error in plan.errors:
            sys.stderr.write("  - %s\n" % error)
        return 2
    run = run_plan(plan.commands, cwd=os.getcwd())
    if not run.ok:
        sys.stderr.write("FAILED: implementation-green (exit %d): %s\n"
                         % (run.failed.returncode, " ".join(run.failed.args)))
        if run.failed.output.strip():
            sys.stderr.write(run.failed.output.rstrip() + "\n")
        return 1
    verb = "updated PR #%s" % plan.pr_number if plan.updated else "opened PR"
    made = " (created %s)" % plan.feature if plan.created_feature else ""
    print("OK: %s for #%s against %s%s; moved to %s" %
          (verb, story["number"], plan.base, made, IN_REVIEW_LABEL))
    return 0


def main(argv):
    if argv and argv[0] == "green":
        return _cmd_green(argv[1:])
    sys.stderr.write("usage: ralph_implementation.py green STORY [CONFIG] [PRD]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
