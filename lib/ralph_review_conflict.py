"""One attempt by the Implementation Agent at a conflicting base (#219, ADR-0011).

The agent works in the Slot, on a detached ``HEAD`` with the merge in progress,
and publishes nothing.  This module prepares that merge, launches the agent,
puts the Slot back as it was, and checks the result mechanically.  Deciding
whether an attempt is due, parking the Story and publishing the result belong
to :mod:`ralph_review_update`.
"""
import json
import os
import re
import sys

try:
    import jsonschema
except ImportError:  # pragma: no cover - environment guard
    sys.stderr.write("ralph: jsonschema is required (pip install jsonschema)\n")
    raise

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_agent  # noqa: E402
import ralph_config  # noqa: E402
import ralph_ledger  # noqa: E402
import ralph_review  # noqa: E402
import ralph_review_context  # noqa: E402
import ralph_review_round  # noqa: E402
import ralph_usage  # noqa: E402

read_git = ralph_review_context.read_git
TEXT = ralph_review_context.TEXT

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFLICT_PROMPT = os.path.join(REPO_ROOT, "prompts", "conflict.v1.md")
DEFAULT_SCHEMA = os.path.join(REPO_ROOT, "schema", "conflict.schema.json")

RESOLVED = "resolved"
STOPPED = "stopped"

# After this many resolved conflicts on one Story the next one parks it.
MAX_RESOLUTIONS = 3

# The answer is kept whole in one GitHub comment (65536 characters), beside the
# rest of the base-update record.
MAX_ANSWER = 45000

# How much of the base's history the prompt carries.
MAX_LOG = 20000

# Git's own default; the `conflict-marker-size` attribute sets another.
MARKER_SIZE = 7

# The line git opens a conflict with in a merge into HEAD.
_OPENING = re.compile(br"^(<+) HEAD(?=:|\r?$)", re.MULTILINE)


def _markers(size):
    """What each of the four conflict marker lines of *size* looks like."""
    return [re.compile(pattern % size, re.MULTILINE) for pattern in (
        br"^<{%d}(?: |\r?$)", br"^\|{%d}(?: |\r?$)", br"^={%d}\r?$",
        br"^>{%d}(?: |\r?$)")]


def _text(args, root):
    return read_git(args, root).decode(**TEXT).strip()


def _paths(args, root):
    return [os.fsdecode(path) for path in read_git(args, root).split(b"\0")
            if path]


class Slot:
    """The checkout an attempt borrows, and what it takes to give it back."""

    def __init__(self, root, branch):
        self.root = root
        self.branch = branch
        proc = ralph_review_context.run_git(["symbolic-ref", "-q", "HEAD"], root)
        self.ref = proc.stdout.decode(**TEXT).strip()
        self.commit = _text(["rev-parse", "HEAD"], root)
        self.local = _text(["rev-parse", "refs/heads/%s" % branch], root)
        self.untracked = set(self._untracked())
        self.marker_sizes = {MARKER_SIZE}

    def _untracked(self):
        return _paths(["ls-files", "--others", "--exclude-standard", "-z"],
                      self.root)

    def begin_merge(self, head, base):
        """Detach at *head* with *base* half merged into it."""
        dirty = _text(["status", "--porcelain", "--untracked-files=no"],
                      self.root)
        if dirty:
            # The same policy as `checkout_story_branch`: named, then dropped.
            sys.stderr.write("ralph: discarding uncommitted changes left in the "
                             "checkout: %s\n" % " ".join(dirty.split()))
            read_git(["reset", "-q", "--hard"], self.root)
        read_git(["checkout", "-q", "--detach", head], self.root)
        # Moves nothing: git refuses it when another worktree holds the branch,
        # and then a resolution could not be published from here.
        read_git(["branch", "-f", "--no-track", self.branch, self.local],
                 self.root)
        # A recorded resolution would be applied unseen, and the agent would be
        # asked to explain a conflict that is not there.
        proc = ralph_review_context.run_git(
            ["-c", "rerere.enabled=false", "merge", "--no-commit", "--no-ff",
             base], self.root)
        merging = ralph_review_context.run_git(
            ["rev-parse", "-q", "--verify", "MERGE_HEAD"], self.root)
        if proc.returncode != 1 or merging.returncode:
            raise RuntimeError("git merge: %s" % (
                proc.stderr + proc.stdout).decode(**TEXT).strip())
        self.marker_sizes |= self._sizes_written()

    def _sizes_written(self):
        """How long the conflict markers are that git just wrote.

        Read from the files rather than from `.gitattributes`: which of its
        versions counts in a merge, and whether one applies, is git's business.
        """
        sizes = set()
        for path in _paths(["diff", "--name-only", "--diff-filter=U", "-z"],
                           self.root):
            full = os.path.join(self.root, path)
            if os.path.isfile(full) and not os.path.islink(full):
                with open(full, "rb") as fh:
                    sizes.update(map(len, _OPENING.findall(fh.read())))
        return sizes

    def head(self):
        return _text(["rev-parse", "HEAD"], self.root)

    def restore(self):
        """Back to the commit, branch and files the Slot had. Idempotent."""
        read_git(["reset", "-q", "--hard"], self.root)
        read_git(["checkout", "-q", "-f", "--detach", self.commit], self.root)
        read_git(["branch", "-f", "--no-track", self.branch, self.local],
                 self.root)
        if self.ref:
            read_git(["checkout", "-q", "-f", self.ref[len("refs/heads/"):]],
                     self.root)
        for path in self._untracked():
            full = os.path.join(self.root, path)
            if path not in self.untracked and not os.path.isdir(full):
                os.unlink(full)


def base_commits(root, head, base, paths):
    """The base's commits behind the conflict, newest first, as text."""
    log = ["--literal-pathspecs", "log", "--no-color", "--stat",
           "--format=commit %H%n%n%B", "%s..%s" % (head, base), "--"]
    # A path git invented for the conflict (`file~HEAD`) is in no commit.
    text = _text(log + list(paths), root) or _text(log, root)
    if len(text) > MAX_LOG:
        text = text[:MAX_LOG] + "\n[truncated; read the rest with git log]"
    return text


def conflict_prompt(story, pull_request, base, paths, commits,
                    prompt_path=CONFLICT_PROMPT):
    """The instructions, then the Story, the paths and the base's commits."""
    with open(prompt_path, **TEXT) as fh:
        instructions = fh.read().rstrip()
    return "\n".join([
        instructions, "", "---", "",
        "Story: #%s — %s" % (story["number"], story.get("title", "")),
        "Pull request: #%s" % pull_request.get("number", "?"),
        "Exact head commit: %s" % pull_request["headRefOid"],
        "Base branch: %s" % pull_request["baseRefName"],
        "Base commit: %s" % base,
        "", "## Conflicted paths", "",
        ralph_review_context.fenced(json.dumps(list(paths), indent=2), "json"),
        "", "## Base commits behind the conflict", "",
        ralph_review_context.fenced(commits or "(none)"),
        "", "## The Story", "", (story.get("body") or "").strip(), ""])


def validate_answer(payload, paths, schema_path=DEFAULT_SCHEMA):
    """Errors in the agent's answer; every conflicted path needs its own."""
    if not isinstance(payload, dict):
        return ["(root): the agent returned no conflict result"]
    with open(schema_path, **TEXT) as fh:
        schema = json.load(fh)
    errors = sorted(jsonschema.Draft7Validator(schema).iter_errors(payload),
                    key=lambda e: [str(part) for part in e.absolute_path])
    if errors:
        return [ralph_config.format_error(error) for error in errors]
    if len(ralph_review.record_json(payload)) > MAX_ANSWER:
        return ["(root): the answer is longer than %d characters; it must fit "
                "in one comment" % MAX_ANSWER]
    if payload["outcome"] == STOPPED:
        return []
    explained = [entry["path"] for entry in payload["resolutions"]]
    return (["resolutions: %s has no explanation" % path
             for path in paths if path not in explained]
            + ["resolutions: %s did not conflict" % path
               for path in dict.fromkeys(explained) if path not in paths]
            + ["resolutions: %s is explained more than once" % path
               for path in dict.fromkeys(explained)
               if explained.count(path) > 1])


def _marker_counts(root, commit, path, markers):
    """How many lines of each of *markers* *path* has at *commit*."""
    proc = ralph_review_context.run_git(
        ["cat-file", "blob", "%s:%s" % (commit, path)], root)
    # A path this side does not have holds none.
    text = proc.stdout if proc.returncode == 0 else b""
    return [len(marker.findall(text)) for marker in markers]


def _adds_markers(root, merge, head, base, path, markers):
    """Does *path* hold more marker lines than its two sides account for?

    A file may legitimately hold such lines (documentation, a test fixture), so
    presence alone proves nothing.
    """
    start = ralph_review_context.merge_base(root, base, head)
    ours, theirs, common, merged = (
        _marker_counts(root, commit, path, markers)
        for commit in (head, base, start, merge))
    return any(count > max(a, b, a + b - shared)
               for count, a, b, shared in zip(merged, ours, theirs, common))


def verify(root, head, base, automatic, paths, new, marker_sizes):
    """Check what the agent committed: ``(merge commit, errors)``.

    *automatic* is the tree of Git's own merge, conflicts and all.
    *marker_sizes* are the lengths a conflict marker may have (`Slot`).
    """
    if new == head:
        return None, ["the agent made no merge commit"]
    own = [new, "^" + head, "^" + base]
    merges = _text(["rev-list", "--merges"] + own, root).split()
    if len(merges) != 1:
        return None, ["expected one merge commit on top of %s, found %d"
                      % (head[:12], len(merges))]
    merge, = merges
    parents = _text(["rev-parse", merge + "^@"], root).split()
    if parents != [head, base]:
        return merge, ["the parents of merge commit %s are %s, not the reviewed "
                       "head %s and the base %s"
                       % (merge[:12], ", ".join(p[:12] for p in parents),
                          head[:12], base[:12])]
    changed = _paths(["diff-tree", "-r", "--no-renames", "--name-only", "-z",
                      automatic, merge], root)
    errors = ["merge commit %s changes %s, which did not conflict; such a "
              "change belongs in a separate commit" % (merge[:12], path)
              for path in changed if path not in paths]
    markers = [marker for size in sorted(marker_sizes)
               for marker in _markers(size)]
    errors += ["%s still holds conflict markers" % path for path in paths
               if _adds_markers(root, merge, head, base, path, markers)]
    return merge, errors


class Attempt:
    """What came of one attempt: a verified new head, or why there is none."""

    def __init__(self, errors, head=None, conflict=None, made=None):
        self.ok = not errors
        self.errors = errors
        self.head = head
        self.conflict = conflict
        # What the agent left on HEAD, accepted or not.
        self.made = made


def attempt(story, pull_request, config, root, base, automatic, paths, slot,
            comments=None):
    """Launch the agent on the merge *slot* has in progress; judge the result.

    The Slot is given back before the result is judged. The caller restores it
    too, so an exception on the way loses nothing.
    """
    head = pull_request["headRefOid"]
    prompt = conflict_prompt(story, pull_request, base, paths,
                             base_commits(root, head, base, paths))
    outcome, errors = ralph_agent.launch_role(config, "implementation", prompt,
                                              story=story, no_publish=root)
    if outcome is None:
        return Attempt(errors)
    event = ralph_usage.invocation_event(
        outcome.usage, role="implementation", phase=ralph_usage.CONFLICT,
        model=outcome.model, provider=outcome.provider, story=story["number"],
        pull_request=pull_request.get("number"), head=head)
    ralph_usage.emit(event)
    ralph_ledger.record(story["number"], event, cwd=root, comments=comments)

    new = slot.head()
    slot.restore()
    if outcome.kind != ralph_agent.NORMAL:
        return Attempt(ralph_agent.failure_report("implementation agent",
                                                  outcome), made=new)
    answer = ralph_review_round.extract_result(outcome.output)
    errors = validate_answer(answer, paths)
    if errors:
        return Attempt(errors, made=new)
    # A human who takes over is told what was tried, not only why it failed.
    tried = ["the agent tried: %s" % answer["summary"]]
    if answer["outcome"] == STOPPED:
        return Attempt(tried + ["the agent stopped: %s" % answer["reason"]],
                       made=new)
    merge, errors = verify(root, head, base, automatic, paths, new,
                           slot.marker_sizes)
    if errors:
        return Attempt(tried + errors, made=new)
    return Attempt([], head=new, made=new, conflict={
        "merge": merge, "paths": list(paths), "model": outcome.model,
        "summary": answer["summary"], "resolutions": answer["resolutions"]})
