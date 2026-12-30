"""Pure story-selection engine for the Ralph Loop (US-004, ADR-0002).

Given the superproject backlog (GitHub issues in `gh --json` shape), decide the
single next action Ralph should take -- resume active work, start a
ready one, do nothing, or halt -- and change nothing. The decision is a pure
function over a normalized story list (no network, no LLM) so the crown-jewel
logic stays deterministic and unit-testable; the CLI wrapper (`ralph --dry-run`)
does the live gh scan and the printing.

Rules (ADR-0002, CONTEXT.md):
  - Resume-first: any active story (`state:in-progress` or `state:in-review`)
    is chosen before any `state:ready` scan. In Review remains active for the
    whole model-review negotiation and is never offered as fresh work.
  - Ordering: key is (prio, afk-before-hil, issue#) ascending. Within the same
    prio:N -- and among prio-less stories -- type:afk sorts ahead of type:hil,
    with lowest issue number (FIFO) as the final tiebreak. An explicit prio:N
    still wins absolutely over any type ranking. prio is optional (ADR-0002):
    a story with no prio:N sorts as lowest priority (prio = +inf).
  - state:blocked stories and design-decision Blockers (ready-for-human, kept
    out of state:ready) are skipped.
  - Dependencies: a `Depends on: #N` edge is satisfied only when #N is Passing,
    i.e. closed -- an AFK dep only once merged, a HIL dep only once bench-
    verified; both surface as the referenced issue being closed. A story blocked
    by an unverified HIL dependency (still open, e.g. state:awaiting-bench) is
    never selected.
  - PRDs and Features (ADR-0002 amendments, ADR-0006): a `prd`-labeled issue is
    never selected as work, whatever state:* it carries. A Feature story
    inherits its PRD's unsatisfied `Depends on:` edges. Reachability: a closed
    Feature story means "on its unmerged feature branch", not "in the base
    branch", so a dependency edge onto a Feature story is satisfiable only from
    a same-Feature story -- from another Feature's story or an Orphan Story it
    is never satisfied. Deps on Orphan Stories and PRDs keep closed-means-
    satisfied (a closed PRD means the whole Feature merged into base).
  - Claims (ADR-0008): a Story another holder claims is skipped, and so is
    every Story of a Feature whose PRD another holder claims (one Slot per
    Feature, #141); selection goes on with the rest of the backlog.
  - Agent Bench Verification (ADR-0012): where `bench.verifier` is `agent`, a
    HIL story at `state:awaiting-bench` is work for a Bench Agent, after any
    resume and before any start: once verified it unblocks its dependants.
    One whose bench run is `continuing` is skipped until its next check (#187).
  - `needs-human` on a `state:blocked` story is the circuit breaker's mark:
    the loop halts. On any other story it parks that story alone (#114): it is
    waiting on a human, so it is neither resumed nor started, and selection
    goes on with the rest of the backlog.
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_config  # noqa: E402
import ralph_story  # noqa: E402

NEEDS_HUMAN_LABEL = "needs-human"

RESUME = "resume"
BENCH = "bench"
START = "start"
NO_WORK = "no-work"
HALT = "halt"


class Action:
    def __init__(self, kind, story=None, reason=""):
        self.kind = kind
        self.story = story
        self.number = story["number"] if story else None
        self.reason = reason

    def __repr__(self):
        if self.number is not None:
            return "Action(%s #%s)" % (self.kind, self.number)
        return "Action(%s)" % self.kind


def normalize(raw_issues):
    """Turn `gh --json` issue dicts into the flat records the engine consumes.

    Reuses the story-format field extraction (labels + Depends on: parsing) and
    adds the gh open/closed state (`closed`) and the `needs-human` flag. Pure.
    """
    stories = []
    for raw in raw_issues:
        fields = dict(ralph_story.validate_story(raw).fields)
        names = ralph_story._label_names(raw)
        gh_state = raw.get("state") or "OPEN"
        fields["closed"] = str(gh_state).upper() == "CLOSED"
        fields["needs_human"] = NEEDS_HUMAN_LABEL in names
        stories.append(fields)
    return stories


def _order_key(story):
    prio = story["prio"] if story["prio"] is not None else float("inf")
    type_rank = 0 if story["type"] == "afk" else 1
    number = story["number"] if story["number"] is not None else float("inf")
    return (prio, type_rank, number)


def _is_feature_story(story):
    """A Feature story has a parent PRD; a PRD or an Orphan Story does not."""
    return not story.get("is_prd") and story.get("parent") is not None


def _effective_deps(story, by_number):
    """The story's own `Depends on:` edges plus the ones inherited from its
    PRD (ADR-0002 amended): a Feature story is ineligible while its PRD's
    cross-Feature ordering deps are unsatisfied. A parent absent from the
    scanned backlog contributes nothing.
    """
    deps = list(story["depends_on"])
    parent = story.get("parent")
    if parent is not None:
        prd = by_number.get(parent)
        if prd is not None:
            deps.extend(d for d in prd["depends_on"] if d not in deps)
    return deps


def _dep_satisfied(story, target):
    """Closed-means-satisfied, gated by reachability (ADR-0006): a closed
    Feature story lives on its unmerged feature branch, so only a same-Feature
    dependent can reach its code -- from another Feature's story or an Orphan
    Story the edge is never satisfied. Orphan Stories and PRDs close by
    merging into the base branch, reachable from anywhere.
    """
    if _is_feature_story(target) and story.get("parent") != target.get("parent"):
        return False
    return bool(target.get("closed"))


def _deps_satisfied(story, by_number):
    """A `Depends on:` edge (own or inherited from the PRD) is satisfied only
    when the referenced issue is Passing (closed) *and* its code is reachable
    from the dependent. A dep absent from the scanned backlog is treated as
    already done. Any open dependency (ready/in-progress/in-review/
    awaiting-bench/blocked) -- including an unverified HIL story -- leaves the
    dependent ineligible.
    """
    for dep in _effective_deps(story, by_number):
        target = by_number.get(dep)
        if target is None:
            continue
        if not _dep_satisfied(story, target):
            return False
    return True


def needs_freshness_merge(story, stories):
    """True when a Feature story has a closed out-of-Feature dependency.

    Out-of-Feature means the dependency target is a closed Orphan Story or a
    closed PRD (its code landed in the base branch after the feature branch may
    have forked). Same-Feature siblings live on the feature branch already, so
    they don't trigger a freshness merge. Non-Feature (Orphan) stories never
    need a freshness merge — they branch off base directly. A dependency absent
    from the backlog is conservatively skipped (we don't know its kind).

    Pure: no network, no side effects. Called by the orchestrator to decide
    whether to `git merge <base>` before an iteration (ADR-0006).
    """
    if not _is_feature_story(story):
        return False
    by_number = {s["number"]: s for s in stories if s["number"] is not None}
    for dep in _effective_deps(story, by_number):
        target = by_number.get(dep)
        if target is None:
            continue
        if not target.get("closed"):
            continue
        # Same-Feature sibling: code already on the feature branch.
        if _is_feature_story(target) and target.get("parent") == story.get("parent"):
            continue
        # Closed Orphan Story or closed PRD: code is in base, needs merge.
        return True
    return False


def breaker_tripped(story):
    """True for the circuit breaker's halt mark: needs-human on a blocked story.

    The breaker applies `needs-human` only to a story it counted as
    `state:blocked`; a story parked on a human keeps its own state label.
    Telling them apart from labels alone keeps selection one backlog read.
    """
    return bool(story.get("needs_human")) and story.get("state") == "blocked"


def select_next(stories, claimed=(), bench=False, not_due=()):
    """Pure selection over a normalized story list. Returns an Action.

    *bench* is whether the project lets a Bench Agent verify HIL stories, and
    *not_due* the numbers of those whose next bench check is still ahead. No
    bench action is returned while *claimed* holds `BENCH`: another Slot has
    the project's Bench Claim (#188).
    """
    open_stories = [s for s in stories if not s.get("closed")]

    if any(breaker_tripped(s) for s in open_stories):
        return Action(HALT, reason="needs-human: loop halted, awaiting human")
    # Parked on a human (#114): theirs to release, so not this loop's work.
    open_stories = [s for s in open_stories if not s.get("needs_human")]

    # A prd-labeled issue is never work (ADR-0002): whatever state:* it
    # carries, it must not come back as a start or resume action.
    open_stories = [s for s in open_stories if not s.get("is_prd")]
    # Runtime coordination is supplied by the caller; selection never reads git.
    # A claimed PRD holds back its whole Feature (#141): only a unit of work
    # under `concurrency.feature_exclusive` or the Feature's own integration
    # takes it, and neither may run beside another of the Feature's Stories.
    open_stories = [s for s in open_stories if s["number"] not in claimed
                    and s.get("parent") not in claimed]

    active = [s for s in open_stories
              if s["state"] in ("in-progress", "in-review")
              and not s["is_blocker"]]
    if active:
        return Action(RESUME, sorted(active, key=_order_key)[0])

    if bench and BENCH not in claimed:
        awaiting = [s for s in open_stories
                    if s["state"] == "awaiting-bench" and s["type"] == "hil"
                    and not s["is_blocker"] and s["number"] not in not_due]
        if awaiting:
            return Action(BENCH, sorted(awaiting, key=_order_key)[0])

    by_number = {s["number"]: s for s in stories if s["number"] is not None}
    ready = [s for s in open_stories
             if s["state"] == "ready" and not s["is_blocker"]
             and _deps_satisfied(s, by_number)]
    if ready:
        return Action(START, sorted(ready, key=_order_key)[0])

    return Action(NO_WORK, reason="no eligible ready or active stories")


def next_action(raw_issues, claimed=(), bench=False, not_due=()):
    """Convenience: normalize a raw gh backlog then select the next action."""
    return select_next(normalize(raw_issues), claimed=claimed, bench=bench,
                       not_due=not_due)


def due_action(raw_issues, comments_of, claimed=(), bench=False, not_due=None):
    """(next action, notes on the bench runs passed over for it).

    A caller that wants the Stories passed over hands in a set as *not_due*.

    When a bench run is next due is in the Story's comments, which the backlog
    scan leaves out. *comments_of* (raw issue -> comments) is asked only about a
    Story that would otherwise be the next action, so a Tick with no bench work
    reads nothing more. A Story whose comments cannot be read is passed over:
    the bench is not driven on a guess, and the rest of the backlog goes on.
    """
    by_number = {raw.get("number"): raw for raw in raw_issues}
    not_due, notes = set() if not_due is None else not_due, []
    while True:
        action = next_action(raw_issues, claimed=claimed, bench=bench, not_due=not_due)
        if action.kind != BENCH:
            return action, notes
        import ralph_bench      # only here: most selections have no bench work
        raw = by_number[action.number]
        try:
            due = ralph_bench.not_due_until(raw.get("body"), comments_of(raw))
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
            notes.append("bench #%s is skipped: cannot read its comments: %s"
                         % (action.number, exc))
        else:
            if due is None:
                return action, notes
            notes.append("bench #%s is not due until %s" % (action.number, due))
        not_due.add(action.number)


def ready_features(raw_issues):
    """PRD numbers eligible for the Feature completion pass (ADR-0006).

    A Feature is eligible when its PRD issue is open, carries `prd` and
    `state:ready` (breakdown finished), at least one story names it as
    `Parent:`, and every such story is closed. Pure; returns ascending
    issue numbers.
    """
    return ready_prds(normalize(raw_issues))


def ready_prds(stories):
    """`ready_features` over an already normalized story list."""
    eligible = []
    for prd in stories:
        if not prd.get("is_prd") or prd.get("closed"):
            continue
        if prd.get("state") != "ready":
            continue
        children = [s for s in stories
                    if not s.get("is_prd") and s.get("parent") == prd["number"]]
        if children and all(s.get("closed") for s in children):
            eligible.append(prd["number"])
    return sorted(eligible)


def _scan_gh():
    out = subprocess.run(
        ["gh", "issue", "list", "--state", "all", "--limit", "1000",
         "--json", "number,title,labels,body,state"],
        stdout=subprocess.PIPE, check=True, text=True).stdout
    return json.loads(out or "[]")


def _gh_comments(raw):
    out = subprocess.run(
        ["gh", "issue", "view", str(raw["number"]), "--json", "comments"],
        stdout=subprocess.PIPE, check=True, text=True).stdout
    return json.loads(out or "{}").get("comments") or []


def _load_backlog(path):
    if path == "-":
        return json.load(sys.stdin)
    with open(path) as fh:
        return json.load(fh)


def blocked_stories(raw_issues):
    """Open story numbers currently at `state:blocked`, ascending.

    A blocked Story is by definition never selected, so the tick cannot learn
    from selection that a human has since arbitrated one.  This is the scan
    that lets it look: few Stories are ever blocked at once (the circuit
    breaker halts the loop before many are), so checking each for a native
    review is cheap.
    """
    return sorted(s["number"] for s in normalize(raw_issues)
                  if not s.get("closed") and not s.get("is_prd")
                  and s.get("state") == "blocked" and s["number"] is not None)


def _claims(remote, cwd):
    """Claim name -> holder, for the Claims a dry run skips.

    The Tick asks as a Slot (*remote*): its own Claims do not hold it back, and
    not knowing the others' is an error. A human asks what is picked up next,
    so whatever any Slot is already working on is left out, Slot 1 included;
    without a readable origin the answer is still useful, with a warning.
    """
    import ralph_claim
    if remote:
        who = ralph_claim.holder(os.environ)
        return {name: holder for name, holder in ralph_claim.live_claims(cwd).items()
                if holder != who}
    try:
        return ralph_claim.live_claims(cwd)
    except (ValueError, OSError) as exc:
        sys.stderr.write("ralph: cannot read the Claims, so a Story another Slot "
                         "is working on may be shown as next: %s\n" % exc)
        return {}


def _print_graph(stories, claims, bench, not_due):
    import shutil
    import socket
    import ralph_graph
    tty = sys.stdout.isatty()
    print()
    print(ralph_graph.render(
        ralph_graph.plan(stories, claims, bench=bench, not_due=not_due),
        width=shutil.get_terminal_size((120, 24)).columns,
        color=tty and not os.environ.get("NO_COLOR"), host=socket.gethostname()))


def main(argv):
    claimed = set()
    given = "--claimed-issues" in argv
    if given:
        argv = list(argv)
        index = argv.index("--claimed-issues")
        try:
            claimed = {n if n == BENCH else int(n)
                       for n in argv[index + 1].replace(",", " ").split()}
        except (IndexError, ValueError):
            sys.stderr.write("ralph: --claimed-issues requires issue numbers\n")
            return 2
        del argv[index:index + 2]
    remote = "--remote-claims" in argv
    # A person at a terminal gets the graph; a caller that parses the output
    # (the Tick) gets the action alone.
    graph = "--graph" in argv or sys.stdout.isatty()
    argv = [a for a in argv if a not in ("--remote-claims", "--graph")]
    mode = "dry-run"
    if argv and argv[0] == "blocked-stories":
        mode = "blocked-stories"
        argv = argv[1:]
    elif argv and argv[0] == "ready-features":
        mode = "ready-features"
        argv = argv[1:]
    elif argv and argv[0] == "needs-freshness":
        mode = "needs-freshness"
        argv = argv[1:]
    path = None
    issue_number = None
    if mode == "needs-freshness":
        if len(argv) < 1:
            sys.stderr.write(
                "usage: ralph_select.py needs-freshness ISSUE# [BACKLOG_JSON | -]\n")
            return 2
        try:
            issue_number = int(argv[0])
        except ValueError:
            sys.stderr.write("ralph: ISSUE# must be numeric\n")
            return 2
        if len(argv) > 1:
            path = argv[1]
    else:
        if argv:
            if argv[0] in ("-h", "--help"):
                sys.stderr.write(
                    "usage: ralph_select.py [ready-features|needs-freshness ISSUE#] [BACKLOG_JSON | -]\n")
                return 2
            path = argv[0]
    claims = {}
    # Neither a backlog nor a set of Claims that was handed over has origin's
    # Claims added to it unless they are asked for.
    if remote or (mode == "dry-run" and path is None and not given):
        # The Tick's per-pass read of origin's Claims (#181), here rather than
        # in a `--claimed-issues` process of its own before every selection.
        try:
            claims = _claims(remote, os.getcwd())
        except (ValueError, OSError) as exc:
            sys.stderr.write("ralph: --remote-claims: %s\n" % exc)
            return 2
    for name in claimed:
        claims.setdefault(name, None)
    try:
        raw = _load_backlog(path) if path is not None else _scan_gh()
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read backlog: %s\n" % exc)
        return 2
    except subprocess.CalledProcessError as exc:
        sys.stderr.write("ralph: gh scan failed: %s\n" % exc)
        return 2

    if mode == "ready-features":
        for number in ready_features(raw):
            print(number)
        return 0

    if mode == "blocked-stories":
        for number in blocked_stories(raw):
            print(number)
        return 0

    if mode == "needs-freshness":
        stories = normalize(raw)
        target = next((s for s in stories if s["number"] == issue_number), None)
        if target is None:
            sys.stderr.write("ralph: issue #%d not found in backlog\n" % issue_number)
            return 2
        print("yes" if needs_freshness_merge(target, stories) else "no")
        return 0

    config_path = os.environ.get("RALPH_CONFIG") or ".ralph.yml"
    # A backlog that was handed over is judged by the comments it holds.
    bench, not_due = ralph_config.bench_verifier(config_path) == "agent", set()
    action, notes = due_action(
        raw, _gh_comments if path is None else lambda issue: issue.get("comments"),
        claimed=set(claims), bench=bench, not_due=not_due)
    # On stderr: the Tick reads the action from stdout, and logs these.
    for note in notes:
        sys.stderr.write("ralph: %s\n" % note)
    if action.number is not None:
        print("%s #%s" % (action.kind, action.number))
    else:
        print(action.kind)
    if graph:
        _print_graph(normalize(raw), claims, bench, not_due)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
