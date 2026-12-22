"""Diff-first, commit-bound context for one Review Agent round (#50).

The bundle deliberately contains durable repository/PR evidence only.  It is
not a session handoff and never reads an implementation-agent transcript.
Review Agents may inspect the checkout separately through the read-only launch
policy in :mod:`ralph_agent`.
"""
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_config  # noqa: E402
import ralph_handoff  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_criteria  # noqa: E402


class ContextResult:
    def __init__(self, ok, errors, text="", head=None, round_no=None,
                 mapping=""):
        self.ok = ok
        self.errors = errors
        self.text = text
        self.head = head
        self.round_no = round_no
        # The Criteria Mapping as rendered in the bundle, for the pull request.
        self.mapping = mapping


def fenced(text, info=""):
    """*text* in a code fence that nothing inside it can close."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return "%s%s\n%s\n%s" % (fence, info, text.rstrip("\n"), fence)


def _section(body, heading):
    pattern = (r"^#{1,6}\s+%s\s*$\n(.*?)(?=^#{1,6}\s+|\Z)"
               % re.escape(heading))
    match = re.search(pattern, body or "", re.MULTILINE | re.DOTALL | re.IGNORECASE)
    content = match.group(1).strip() if match else ""
    # Canonical Story metadata follows the final Markdown section without its
    # own heading; it is selection state, not acceptance evidence.
    content = re.split(r"^\s*(?:Parent|Depends on):", content,
                       maxsplit=1, flags=re.MULTILINE | re.IGNORECASE)[0]
    return content.strip()


def _oid(pr, name):
    direct = pr.get(name + "RefOid")
    nested = pr.get(name)
    if direct:
        return direct
    if isinstance(nested, dict):
        return nested.get("oid") or nested.get("sha")
    return None


def _author(item):
    # `gh pr view --json` nests the login under "author"; the REST endpoint the
    # inline threads come from nests it under "user".
    author = (item or {}).get("author") or (item or {}).get("user")
    return author.get("login") if isinstance(author, dict) else (author or "unknown")


def durable_discussion(pr):
    """Return sanitized, durable PR discussion in chronological input order.

    Story comments are intentionally not accepted here: that is where Handoffs,
    Attempts, and implementation session notes live.  The only collaboration
    evidence admitted is the pull request's ordinary comments, its reviews, and
    the inline review threads hanging off them.

    The threads matter because that is where a human who steps in early says
    so.  A person replying "the finding is right, but fix it in the caller"
    before the negotiation deadlocks is arbitrating, and a next round that
    could not see it would re-litigate a question a human already answered.
    """
    result = []
    for kind, items in (("comment", pr.get("comments") or []),
                        ("review", pr.get("reviews") or []),
                        ("thread_reply", pr.get("reviewThreads") or [])):
        for item in items:
            body = (item or {}).get("body") or ""
            if ralph_handoff.HANDOFF_MARKER in body:
                continue
            entry = {"kind": kind, "author": _author(item), "body": body}
            for key in ("state", "submittedAt", "createdAt", "path", "line"):
                if (item or {}).get(key) is not None:
                    entry[key] = item[key]
            result.append(entry)
    return result


# What a later round is for, stated in the bundle itself rather than left to
# the reviewer's discretion.  Round one is the full in-scope review; every
# round after it adjudicates what round one raised and inspects the fixes made
# for it.  A late blocker is still possible -- a fix can break something, and a
# serious defect missed once should not become unreportable -- but it is the
# exception, and taking it does not buy the negotiation another round.
LATER_ROUND_SCOPE = """\
This is round %d, so it is not a fresh review of the whole change. Adjudicate
the findings recorded above and inspect the fixes made for them:

- For each open finding, decide from the current head and the answer given
  whether to **uphold** it or **withdraw** it, and say which by its identifier.
  A finding that was disputed with evidence is withdrawn unless you can show
  the evidence is wrong.
- Do not re-open settled findings, and do not raise new preferences, refactors
  or observations you could have made in round one. The goalposts do not move.
- You may raise **one kind** of new blocking finding: a regression the fixes
  themselves introduced, or a serious correctness or safety defect that was
  missed. Nothing else qualifies, and raising one does not extend the round
  limit -- the negotiation still ends where it would have ended."""


# A resolved conflict is code neither side's review ever saw (#219).
RESOLUTION_SCOPE = """\
Nobody reviewed these resolutions when they were made, so judge each one **in
full**, whatever round this is. Check that the result keeps what both sides
intended, and that the explanation is true. The diff above does not show this:
a base change that was lost looks there like ordinary Story work, or like
nothing at all. Raise a wrong resolution as a blocking `defect`."""


def _resolution_lines(resolutions, for_role):
    if not resolutions:
        return []
    lines = ["## Resolved Conflicts with the Base", ""]
    if for_role == "review":
        lines += [RESOLUTION_SCOPE, ""]
    for record, diff in resolutions:
        conflict = record["conflict"]
        lines += [
            "### Merge commit %s" % conflict["merge"], "",
            "It merged base commit %s into %s. The Implementation Agent's "
            "explanation:" % (record["base"], record["from"]), "",
            fenced(json.dumps({key: conflict.get(key) for key in
                               ("summary", "resolutions")}, indent=2), "json"),
            "",
            "What it changed in Git's automatic merge (`git show "
            "--remerge-diff`):", "", fenced(diff or "(nothing)", "diff"), ""]
    return lines


def build_context(story, pull_request, diff, guidance, domain_decisions,
                  ci_status, round_no, history=None, for_role="review",
                  resolutions=(), mapping=""):
    """Build one deterministic Markdown review bundle from supplied evidence.

    Both roles read the same evidence, including the earlier rounds once there
    are any.  Only the reviewer is given the scope directive that goes with
    them: it says what *judging* a later round means, and handing it to the
    model being judged would be handing it someone else's instructions.
    """
    errors = []
    if not isinstance(round_no, int) or isinstance(round_no, bool) or round_no < 1:
        errors.append("round: must be a positive integer")
    if not ralph_review.is_managed_pr(pull_request):
        errors.append("pull_request: missing Ralph-managed marker")
    head = _oid(pull_request, "head")
    base = _oid(pull_request, "base")
    if not head:
        errors.append("pull_request/headRefOid: exact head commit is required")
    if not base:
        errors.append("pull_request/baseRefOid: exact base commit is required")
    acceptance = _section(story.get("body") or "", "Acceptance Criteria")
    if not acceptance:
        errors.append("story/body: Acceptance Criteria section is required")
    if errors:
        return ContextResult(False, errors, head=head, round_no=round_no)

    def evidence(items):
        if not items:
            return "(none)"
        chunks = []
        for item in items:
            if isinstance(item, dict):
                name, content = item.get("path", "evidence"), item.get("content", "")
            else:
                name, content = item
            chunks.append("### %s\n\n%s" % (name, content.rstrip()))
        return "\n\n".join(chunks)

    discussion = durable_discussion(pull_request)
    lines = [
        "# Ralph Review Context v1",
        "",
        "Review round: %d" % round_no,
        "Pull request: #%s" % pull_request.get("number", "?"),
        "Story: #%s — %s" % (story.get("number", "?"), story.get("title", "")),
        "Base commit: %s" % base,
        "Exact head commit: %s" % head,
        "",
    ]
    if for_role == "review":
        # The reviewer's boundary only. The same bundle reaches the
        # Implementation Agent answering a round, whose job is to append fix
        # commits: told this, codex obeyed it and answered every finding
        # "unresolved" without a commit (autopilot_controller PR #94).
        lines += ["The checkout may be explored read-only. Do not edit files, "
                  "create commits, push, or mutate GitHub.", ""]
    lines += [
        "## Acceptance Criteria", "", acceptance,
        "", ralph_review_criteria.HEADING, "",
        mapping.strip() or "(none recorded for this Story)",
        "", "## Base/Head Diff", "", "```diff", (diff or "").rstrip(), "```",
        "",
    ] + _resolution_lines(resolutions, for_role) + [
        "## Repository Guidance", "", evidence(guidance),
        "", "## Domain Language and Decisions", "", evidence(domain_decisions),
        "", "## Current CI Status", "",
        "```json", json.dumps(ci_status, indent=2, sort_keys=True), "```",
        "", "## Prior Durable Review Discussion", "",
        "```json", json.dumps(discussion, indent=2, sort_keys=True), "```",
        "",
    ]
    if round_no > 1:
        lines += [
            "## Findings and Answers from Earlier Rounds", "",
            "```json", json.dumps(history or [], indent=2, sort_keys=True),
            "```", "",
        ]
        if for_role == "review":
            lines += ["## Scope of This Round", "",
                      LATER_ROUND_SCOPE % round_no, ""]
    return ContextResult(True, [], "\n".join(lines), head=head, round_no=round_no,
                         mapping=mapping)


# How the review path decodes everything it reads -- git and gh output, and the
# repository files that become evidence (#110). Strict UTF-8 let one byte of a
# vendor file in the diff abort every round, wedging the Story in review; with
# replacement the byte reaches the reviewer as U+FFFD and the round goes on.
# Shared by the round and respond modules, so the whole path decodes one way.
TEXT = {"encoding": "utf-8", "errors": "replace"}


def _read(path):
    with open(path, **TEXT) as fh:
        return fh.read()


def repository_evidence(root, changed_paths):
    """Collect scoped guidance plus the repository's domain/decision sources."""
    root = os.path.abspath(root)
    guidance_paths = set()
    root_agents = os.path.join(root, "AGENTS.md")
    if os.path.isfile(root_agents):
        guidance_paths.add(root_agents)
    for changed in changed_paths:
        current = os.path.dirname(os.path.join(root, changed))
        while os.path.commonpath([root, os.path.abspath(current)]) == root:
            candidate = os.path.join(current, "AGENTS.md")
            if os.path.isfile(candidate):
                guidance_paths.add(candidate)
            if os.path.abspath(current) == root:
                break
            current = os.path.dirname(current)
    guidance = [(os.path.relpath(path, root), _read(path))
                for path in sorted(guidance_paths)]

    domain = []
    context = os.path.join(root, "CONTEXT.md")
    if os.path.isfile(context):
        domain.append(("CONTEXT.md", _read(context)))
    adr_dir = os.path.join(root, "docs", "adr")
    if os.path.isdir(adr_dir):
        for name in sorted(os.listdir(adr_dir)):
            path = os.path.join(adr_dir, name)
            if name.endswith(".md") and os.path.isfile(path):
                domain.append((os.path.relpath(path, root), _read(path)))
    return guidance, domain


def _git(args, root):
    proc = subprocess.run(["git"] + list(args), cwd=root,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          **TEXT)
    if proc.returncode:
        raise RuntimeError(proc.stdout.strip() or "git command failed")
    return proc.stdout


def _load(path):
    with open(path, **TEXT) as fh:
        return json.load(fh)


def run_git(args, root, input=None):
    """Run git with bytes in and out, and stderr kept apart from the answer."""
    return subprocess.run(["git"] + list(args), cwd=root, input=input,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def read_git(args, root, input=None):
    """What git answered, as bytes; a failure raises with git's own words."""
    proc = run_git(args, root, input=input)
    if proc.returncode:
        raise RuntimeError("git %s: %s" % (
            args[0], proc.stderr.decode(**TEXT).strip() or
            "exited %d" % proc.returncode))
    return proc.stdout


def branch_tips(root, *branches):
    """The commits these branches are at on origin right now, all present here.

    Asked of origin, because neither a tracking ref nor the ``baseRefOid``
    GitHub reports is the current tip (PR #215 reported an older one).  No
    tracking ref is written: Slots share them, and two fetches of one ref
    collide on its lock.
    """
    refs = ["refs/heads/%s" % branch for branch in branches]
    listed = read_git(["ls-remote", "origin"] + refs, root).decode(**TEXT)
    found = {ref: oid for oid, _, ref in
             (line.partition("\t") for line in listed.splitlines())}
    missing = [ref for ref in refs if ref not in found]
    if missing:
        raise RuntimeError("origin has no %s" % ", ".join(missing))
    tips = [found[ref] for ref in refs]
    if any(run_git(["cat-file", "-e", oid + "^{commit}"], root).returncode
           for oid in tips):
        read_git(["fetch", "--quiet", "--no-tags", "--refmap=", "origin"] + refs,
                 root)
    return tips


def merge_base(root, base, head):
    """Where *head* last met *base*: its own change is everything after it."""
    return read_git(["merge-base", base, head], root).decode(**TEXT).strip()


def at_own_change(pull_request, root):
    """This pull request with ``baseRefOid`` where its own change begins (#168).

    On a head that fell behind, a diff against any base tip also shows the
    base's newer changes, reversed, as if the Story had made them.  A merged
    pull request is left alone: its base contains it.
    """
    branch = (pull_request or {}).get("baseRefName")
    head = _oid(pull_request or {}, "head")
    if not branch or not head or pull_request.get("state") == "MERGED":
        return pull_request
    base, = branch_tips(root, branch)
    return dict(pull_request, baseRefOid=merge_base(root, base, head),
                baseRefName=None)


def head_diff(pull_request, root):
    """The Story's own diff, read at an exactly-resolved head.

    A bundle bound to a moving ref would have the reviewer judging a head that
    no longer exists, so the head is asserted to resolve to itself first.
    """
    pull_request = at_own_change(pull_request, root)
    head, base = _oid(pull_request, "head"), _oid(pull_request, "base")
    if not head or not base:
        # Refused here rather than deeper: without both exact commits there is
        # no diff to read, and a bundle bound to anything less than an exact
        # head is not evidence about a reviewable commit.
        raise RuntimeError(
            "pull request is missing an exact base/head commit (base=%s, head=%s)"
            % (base, head))
    if _git(["rev-parse", head], root).strip() != head:
        raise RuntimeError("pull request head did not resolve exactly")
    changed = _git(["diff", "--name-only", base, head], root).splitlines()
    return _git(["diff", "--no-ext-diff", base, head], root), changed


def remerge_diff(root, merge, paths=()):
    """How *merge* differs from the merge Git would have made on its own."""
    return read_git(
        ["--literal-pathspecs", "show", "--remerge-diff", "--format=",
         "--no-color", "--no-ext-diff", "--no-textconv", merge, "--"]
        + list(paths), root).decode(**TEXT)


def resolutions_in(root, comments, head):
    """The recorded conflict resolutions *head* really contains, oldest first.

    A record is posted before its push, so one may name a head that was never
    published.
    """
    return [record for record in ralph_review.resolutions(comments)
            if run_git(["merge-base", "--is-ancestor", record["head"], head],
                       root).returncode == 0]


def bundle_for(story, pull_request, round_no, root, comments=None,
               for_role="review", config=None):
    """Assemble one round's bundle from the checkout at *root*.

    Returns ``(ContextResult, diff)``: the round needs the same diff again to
    check a finding's source location against what was actually reviewed.
    ``comments`` are the Story's, carrying the recorded rounds a later review
    adjudicates; round one has nothing to read there.  ``config`` says where the
    Evidence folder, and so the Criteria Mapping, is.
    """
    # Resolved once, so the bundle names the very commit its diff starts from.
    pull_request = at_own_change(pull_request, root)
    diff, changed = head_diff(pull_request, root)
    mapping = ralph_review_criteria.collect(
        story, _oid(pull_request, "head"), ralph_review_criteria.folder_of(config),
        lambda args: _git(args, root),
        lambda: (pull_request.get("url") or "").partition("/pull/")[0])
    guidance, domain = repository_evidence(root, changed)
    return build_context(story, pull_request, diff, guidance, domain,
                         pull_request.get("statusCheckRollup") or [],
                         round_no,
                         history=ralph_review.negotiation_history(comments),
                         for_role=for_role, mapping=mapping,
                         resolutions=[
                             (record, remerge_diff(root, record["conflict"]["merge"]))
                             for record in resolutions_in(
                                 root, comments, _oid(pull_request, "head"))]
                         ), diff


def _cmd_bundle(rest):
    if len(rest) not in (3, 4):
        sys.stderr.write(
            "usage: ralph --review-context STORY PR ROUND [ROOT]\n")
        return 2
    story_path, pr_path, raw_round = rest[:3]
    root = os.path.abspath(rest[3] if len(rest) == 4 else os.getcwd())
    try:
        story, pr = _load(story_path), _load(pr_path)
        config, config_path = None, os.path.join(root, ".ralph.yml")
        if os.path.isfile(config_path):
            validated = ralph_config.load_and_validate(config_path)
            if not validated.ok:
                raise ValueError("invalid .ralph.yml: %s"
                                 % "; ".join(validated.errors))
            config = validated.config
        result, _ = bundle_for(story, pr, int(raw_round), root, config=config)
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not assemble review context: %s\n" % exc)
        return 2
    if not result.ok:
        sys.stderr.write("REFUSED: review context\n")
        for error in result.errors:
            sys.stderr.write("  - %s\n" % error)
        return 2
    sys.stdout.write(result.text)
    return 0


def main(argv):
    if argv and argv[0] == "bundle":
        return _cmd_bundle(argv[1:])
    sys.stderr.write("usage: ralph_review_context.py bundle STORY PR ROUND [ROOT]\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
