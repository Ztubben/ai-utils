"""Bring an In Review Story up to date with its base (#168, ADR-0011).

The last step before completion: the base is merged into the pull request's own
head, so what merges was tested against the base it lands on.  Everything is
computed on git objects, never in the Slot's working tree, so a conflict leaves
nothing behind there.

CI never carries over to the new head.  The model review and a human approval
do, when the Story's own change is provably the same before and after.
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_agent  # noqa: E402
import ralph_claim  # noqa: E402
import ralph_failure  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_complete  # noqa: E402
import ralph_review_context  # noqa: E402
import ralph_review_human  # noqa: E402
import ralph_review_render  # noqa: E402
import ralph_review_round  # noqa: E402

read_git = ralph_review_context.read_git
TEXT = ralph_review_context.TEXT

# What `update` returns when the base conflicts and the Story was parked. Not an
# exit code: the window turns it into its own ending.
PARKED = "parked"

# Origin could not be read or written. The head is unmoved, so the next poll of
# the same window may simply try again.
EXIT_RETRY = ralph_agent.EXIT_INFRASTRUCTURE_FAILURE


def behind(pull_request, root):
    """Does this head lack its base's current tip? Raises when it cannot tell."""
    branch = pull_request.get("baseRefName")
    if not branch:
        raise RuntimeError("baseRefName: the pull request names no base branch")
    base, _ = ralph_review_context.branch_tips(
        root, branch, pull_request["headRefName"])
    return not _contains(root, pull_request["headRefOid"], base)


def _contains(root, head, base):
    proc = ralph_review_context.run_git(
        ["merge-base", "--is-ancestor", base, head], root)
    if proc.returncode not in (0, 1):
        raise RuntimeError("git merge-base: %s"
                           % proc.stderr.decode(**TEXT).strip())
    return proc.returncode == 0


def merge(root, head, base, message):
    """Merge *base* into *head* as objects: ``(commit, conflicted paths)``.

    The first parent is the exact reviewed head, so it stays an ancestor.
    """
    proc = ralph_review_context.run_git(
        ["merge-tree", "--write-tree", "--name-only", "--no-messages", "-z",
         head, base], root)
    # A conflict still prints its tree. A commit git cannot read exits 1 as well,
    # and prints nothing: that is a failure, and must never park the Story.
    if proc.returncode not in (0, 1) or not proc.stdout:
        raise RuntimeError("git merge-tree: %s"
                           % proc.stderr.decode(**TEXT).strip())
    tree, *paths = [part.decode(**TEXT)
                    for part in proc.stdout.split(b"\0") if part]
    if proc.returncode == 1:
        return None, list(dict.fromkeys(paths))
    commit = read_git(["commit-tree", tree, "-p", head, "-p", base,
                       "-m", message], root)
    return commit.decode(**TEXT).strip(), []


def own_patch(root, base, head, paths=None):
    """The patch id of *head*'s own change against *base*, or None.

    None is "nothing to compare": an empty or an unreadable change. It equals
    no other patch, so nothing ever carries on the strength of it.
    """
    if paths is not None and not paths:
        return None
    try:
        start = ralph_review_context.merge_base(root, base, head)
        # Pathspecs are literal, because a file may be named like a glob.
        diff = read_git(
            ["--literal-pathspecs", "diff", "--no-ext-diff", "--no-textconv",
             "--no-color", "--no-renames", "--binary", "--full-index",
             start, head, "--"] + list(paths or []), root)
        found = read_git(["patch-id", "--stable"], root, input=diff).split()
    except (OSError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not read the Story's own change at %s: "
                         "%s\n" % (head, exc))
        return None
    return found[0].decode() if found else None


def _same(before, after):
    return before is not None and before == after


def _own_paths(root, base, head):
    start = ralph_review_context.merge_base(root, base, head)
    names = read_git(["diff", "--name-only", "--no-renames", "-z", start, head],
                     root)
    return [os.fsdecode(name) for name in names.split(b"\0") if name]


def carried(root, pull_request, new, base, comments, review_ok, patterns,
            protected):
    """What of the old head's evidence still holds on *new*: the record.

    ``review``, ``approval`` and ``protected_approval`` each name the head that
    piece was *originally* given on, or None. ``protected`` is what the new head
    touches of the control plane, which is what the last one speaks for.
    """
    old = pull_request["headRefOid"]
    previous = ralph_review.base_update(comments, old) or {}
    approval = ralph_review_human.approval_for(comments, old)
    approved_on = approval["head"] if approval else None
    same = _same(own_patch(root, base, old), own_patch(root, base, new))
    record = {
        "head": new, "from": old, "base": base,
        "review": (previous.get("review") or old) if same and review_ok else None,
        "approval": approved_on if same else None,
        "protected_approval": None, "protected": list(protected)}
    origin = approved_on or previous.get("protected_approval")
    if origin and protected:
        # Against the head the person approved, never the last one: a chain of
        # updates must not drift away from what they read.
        try:
            paths = sorted(set(ralph_review_complete.protected_paths(
                _own_paths(root, base, origin) + _own_paths(root, base, new),
                patterns)))
        except (OSError, RuntimeError) as exc:
            sys.stderr.write("ralph: could not compare the approved protected "
                             "paths: %s\n" % exc)
            paths = []
        if _same(own_patch(root, base, origin, paths),
                 own_patch(root, base, new, paths)):
            record["protected_approval"] = origin
    return record


def publish_commands(story, record):
    """What follows the push, in the order that fails safe.

    The status first: a record promising a review whose status never landed
    would leave a head nobody reviews again. A status without its record is
    only reviewed once more.
    """
    commands = []
    if record["review"]:
        commands.append([
            "gh", "api", "--method", "POST",
            "repos/{owner}/{repo}/statuses/%s" % record["head"],
            "-f", "state=success",
            "-f", "context=" + ralph_review_render.CHECK_CONTEXT,
            "-f", "description=Carried over from %s: the base was merged in "
                  "and the change is identical" % record["review"][:12]])
    commands.append(["gh", "issue", "comment", str(story["number"]), "--body",
                     ralph_review.base_update_record(record)])
    return commands


def conflict_need(pull_request, base, paths):
    """What a person must do about a base that conflicts with the Story."""
    return (
        "Pull request #%s conflicts with its base `%s` (at %s), so Ralph cannot "
        "bring it up to date and it cannot merge. The conflicted paths:\n\n%s\n\n"
        "Merge `%s` into `%s`, resolve the conflicts and push the branch "
        "(without rewriting its history)."
        % (pull_request.get("number", "?"), pull_request["baseRefName"],
           base[:12],
           "\n".join("- `%s`" % path for path in paths)
           or "- (git named none)",
           pull_request["baseRefName"], pull_request["headRefName"]))


def _local_ref(root, branch):
    """What the local Story ref names, or None when there is none."""
    proc = ralph_review_context.run_git(
        ["rev-parse", "--verify", "-q", "refs/heads/%s" % branch], root)
    return proc.stdout.decode(**TEXT).strip() if proc.returncode == 0 else None


def ensure_branch(pull_request, root):
    """Create the local Story branch from origin's when this clone has none.

    Any machine may resume a Story (ADR-0008), also one that never worked it.
    The window does this before `update`, which itself never invents a ref.
    """
    branch = pull_request["headRefName"]
    if _local_ref(root, branch) is None:
        tip, = ralph_review_context.branch_tips(root, branch)
        read_git(["branch", "--no-track", branch, tip], root)


def _move_branch(root, branch, commit):
    """Point the local Story branch at *commit*, leaving every file alone.

    A Slot that has it checked out detaches first, at the same commit, so its
    files still match its HEAD. ``git branch`` itself refuses to move a branch
    another worktree holds.
    """
    proc = ralph_review_context.run_git(["symbolic-ref", "-q", "HEAD"], root)
    if proc.stdout.decode(**TEXT).strip() == "refs/heads/%s" % branch:
        read_git(["checkout", "-q", "--detach"], root)
    read_git(["branch", "-f", "--no-track", branch, commit], root)


def _run(commands, root, what):
    run = ralph_review_render.run_plan(commands, cwd=root)
    if run.ok:
        return True
    sys.stderr.write("FAILED: %s (exit %d): %s\n%s\n" % (
        what, run.failed.returncode, " ".join(run.failed.args[:3]),
        run.failed.output.strip()))
    return False


def update(story, pull_request, config, root, protected=(), comments=None):
    """Merge the base into this pull request's head and push it.

    Returns 0 when the next poll should look again, `PARKED` when the base
    conflicts, `EXIT_RETRY` when origin did not answer or another worktree holds
    the branch, 1 when GitHub refused a write, there is no local Story ref to
    publish (`ensure_branch`), or that ref holds commits the pull request lacks.
    *protected* are the control-plane paths of the current head.
    `ClaimLost` is not caught: it ends the window.
    """
    number = story["number"]
    ttl = config["concurrency"]["claim_ttl"]
    try:
        if comments is None:
            comments = ralph_review_round.story_comments(number, root)
        base_branch = pull_request.get("baseRefName")
        branch = pull_request.get("headRefName")
        old = pull_request["headRefOid"]
        if not base_branch or not branch:
            raise RuntimeError("the pull request names no base or head branch")
        base, tip = ralph_review_context.branch_tips(root, base_branch, branch)
        if tip != old:
            print("OK: #%s's head moved to %s while it was read; looking again"
                  % (number, tip))
            return 0
        if _contains(root, old, base):
            return 0
        new, conflicts = merge(root, old, base, "Merge %s into %s (#%s)"
                               % (base_branch, branch, number))
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not merge the base into #%s's pull "
                         "request: %s\n" % (number, exc))
        return EXIT_RETRY

    if new is None:
        ralph_claim.fence_mutation(number, root, ttl)
        plan = ralph_failure.park_plan(
            story, conflict_need(pull_request, base, conflicts),
            (config.get("notify") or {}).get("github"))
        return PARKED if _run(plan.commands, root, "park-story") else 1

    gate = ralph_review_complete.gate_for(
        pull_request, comments, protected=protected,
        required=ralph_review_complete.required_checks(config))
    patterns = (config.get("control_plane") or {}).get("protected") or []
    try:
        # The new head contains the base, so the diff from it is its own change.
        now_protected = ralph_review_complete.protected_for(
            dict(pull_request, headRefOid=new, baseRefOid=base,
                 baseRefName=None), config, root)
        record = carried(root, pull_request, new, base, comments,
                         gate.review_ok, patterns, now_protected)
    except (OSError, ValueError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not read the updated change of #%s: %s\n"
                         % (number, exc))
        return EXIT_RETRY

    ralph_claim.fence_mutation(number, root, ttl)
    ref = "refs/heads/%s" % branch
    local = _local_ref(root, branch)
    if local is None:
        sys.stderr.write("REFUSED: base update\n  - %s: no such local ref, so "
                         "there is nothing to publish for #%s\n" % (ref, number))
        return 1
    try:
        if not _contains(root, old, local):
            # Moving the ref would drop work that may exist nowhere else.
            sys.stderr.write(
                "REFUSED: base update\n  - %s: %s holds commits that are not in "
                "the pull request of #%s (at %s); push them or move them to "
                "another branch\n" % (ref, local, number, old))
            return 1
        _move_branch(root, branch, new)
    except (OSError, RuntimeError) as exc:
        sys.stderr.write("ralph: could not move %s to the update of #%s: %s\n"
                         % (ref, number, exc))
        return EXIT_RETRY
    # Never forced: a head that moved meanwhile refuses the push, and the next
    # poll starts from it.
    if not _run([["git", "push", "origin", "%s:%s" % (ref, ref)]],
                root, "base update"):
        try:
            # Nobody published that merge, so no later push may carry it along.
            _move_branch(root, branch, local)
        except (OSError, RuntimeError) as exc:
            sys.stderr.write("ralph: could not move %s back to %s: %s\n"
                             % (ref, local, exc))
        return EXIT_RETRY
    if not _run(publish_commands(story, record), root, "base update"):
        return 1
    print("OK: merged %s at %s into #%s's pull request; %s" % (
        base_branch, base[:12], number,
        "its review carries over from %s" % record["review"][:12]
        if record["review"] else "its new head is owed a review"))
    return 0
