"""The dependency graph `ralph --dry-run` shows a human: pure, no I/O.

`plan` replays the selection engine over a copy of the backlog, so the pick
order is what the Loop itself would choose and is never a second set of rules.
It assumes that every picked Story succeeds, and that Stories already claimed
finish right after the first pick. A HIL Story a human verifies stops at
`state:awaiting-bench`, so what depends on it gets no number: it waits on you.
`render` draws the plan as text.
"""
from dataclasses import dataclass, field
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_select as select  # noqa: E402

RUNNING, YOU, WAITING = "run", "you", "-"
COLORS = {RUNNING: "36", YOU: "33", WAITING: "2"}
MIN_TITLE = 20


@dataclass
class Plan:
    stories: dict                                   # number -> Story, as it is now
    final: dict                                     # number -> Story, after the replay
    claims: dict                                    # Claim name -> holder, or None
    order: list = field(default_factory=list)       # numbers, in the order picked
    reasons: dict = field(default_factory=dict)     # number -> what a human must do
    unlocks: dict = field(default_factory=dict)     # number -> Stories waiting for it
    cycles: set = field(default_factory=set)        # numbers that depend on themselves
    halted_by: list = field(default_factory=list)
    now: bool = True                                # whether the first pick can start now


def unsatisfied(story, by_number):
    """The dependencies, own and inherited, that hold this Story back."""
    return [d for d in select._effective_deps(story, by_number)
            if d in by_number and not select._dep_satisfied(story, by_number[d])]


def _unreachable(story, by_number):
    """Dependencies that closing cannot satisfy: Stories of another Feature."""
    return [d for d in unsatisfied(story, by_number)
            if select._is_feature_story(by_number[d])
            and by_number[d]["parent"] != story.get("parent")]


def _finish(story, benched=False):
    """What a successful unit of work leaves behind."""
    if story["type"] == "hil" and not benched:
        story["state"] = "awaiting-bench"
    else:
        story["closed"] = True


def _replay(stories, claims, bench, not_due):
    """(numbers in the order picked, the Stories once nothing is left to pick,
    whether anything can be picked right now)."""
    sim = [dict(s) for s in stories]
    by_number = {s["number"]: s for s in sim}
    for s in sim:
        if not s["closed"] and select.breaker_tripped(s):
            s["state"] = None       # still parked, but the rest is replayed past the halt
    order, held, later, now = [], set(claims), set(not_due), None
    while True:
        action = select.select_next(sim, claimed=held, bench=bench, not_due=later)
        if now is None:
            now = action.number is not None
        if action.number is not None:
            if action.number not in order and action.number not in claims:
                order.append(action.number)
            _finish(by_number[action.number], benched=action.kind == select.BENCH)
        if held:
            for number in held:
                s = by_number.get(number)
                if s and not s["closed"] and not s["is_prd"] and not s["needs_human"]:
                    _finish(s, benched=bench and s["state"] == "awaiting-bench")
            held = set()
        elif action.number is None and later:
            later = set()
        elif action.number is None:
            merged = select.ready_prds(sim)
            if not merged:
                return order, by_number, now
            for number in merged:
                by_number[number]["closed"] = True


def _reason(story, by_number, bench):
    """What a human must do about a Story the replay left open; None when it
    only waits on other Stories."""
    if story["needs_human"]:
        return "parked: needs-human"
    if story["is_blocker"]:
        return "Blocker: needs your decision"
    if story["is_prd"]:
        if not any(s.get("parent") == story["number"] and not s["is_prd"]
                   for s in by_number.values()):
            return "PRD has no Stories"
        if story["state"] != "ready":
            return "PRD is not state:ready, so its Feature is never merged"
        return None
    if story["state"] == "awaiting-bench":
        return "needs your bench verification"
    if story["state"] == "blocked":
        return "state:blocked"
    if story["state"] is None:
        return "no state: label, so never picked"
    wrong = _unreachable(story, by_number)
    if wrong:
        return "can never start: " + "; ".join(
            "#%d is in another Feature, depend on PRD #%d" % (d, by_number[d]["parent"])
            for d in wrong)
    return None


def _waits_on(story, by_number):
    if not story["is_prd"]:
        return unsatisfied(story, by_number)
    return [s["number"] for s in by_number.values()
            if s.get("parent") == story["number"] and not s["is_prd"] and not s["closed"]]


def _reach(number, edges):
    """Everything `number` transitively waits on; itself only in a cycle."""
    seen, todo = set(), list(edges.get(number, ()))
    while todo:
        n = todo.pop()
        if n not in seen:
            seen.add(n)
            todo.extend(edges.get(n, ()))
    return seen


def _relevant(story):
    """An issue that is part of the backlog, as opposed to any other issue."""
    return bool(story["is_prd"] or story["is_blocker"] or story["needs_human"]
                or story["state"] or story["type"] or story.get("parent"))


def plan(stories, claims=None, bench=False, not_due=()):
    """Replay the selection of normalized *stories* and explain what is stuck.

    *claims* maps the Claims to skip to their holders; *bench* and *not_due*
    are those of `ralph_select.select_next`.
    """
    claims = dict(claims or {})
    by_number = {s["number"]: s for s in stories}
    order, final, now = _replay(stories, claims, bench, not_due)
    result = Plan(by_number, final, claims, order, now=now)
    result.halted_by = sorted(n for n, s in by_number.items()
                              if not s["closed"] and select.breaker_tripped(s))
    left = {n: s for n, s in final.items() if not s["closed"]}
    edges = {n: _waits_on(s, final) for n, s in left.items()}
    needed = {d for n, s in left.items() if _relevant(s) for d in edges[n]}
    for n, s in left.items():
        if not _relevant(s) and n not in needed:
            continue
        reason = _reason(s, final, bench)
        if reason:
            result.reasons[n] = reason
    for n, s in left.items():
        reach = _reach(n, edges)
        if n in reach:
            result.cycles.add(n)
        if s["is_prd"] or not _relevant(s):
            continue
        for root in reach - {n}:
            if root in result.reasons:
                result.unlocks.setdefault(root, []).append(n)
        # Work the Loop would pick up itself, were it not for this.
        if n in result.reasons and not s["is_blocker"] and s["state"] != "awaiting-bench":
            result.unlocks.setdefault(n, []).append(n)
    return result


# --- text --------------------------------------------------------------------

def _clean(text):
    """A title on one line, with nothing a terminal would act on."""
    return "".join(c if c.isprintable() else " " for c in text or "").strip()


def _numbers(numbers):
    return ", ".join("#%d" % n for n in numbers)


def holder_name(holder, host):
    if not holder:
        return "another Slot"
    where, slot = holder.rsplit(":", 1)
    return "Slot " + slot if where == host else "Slot %s on %s" % (slot, where)


def render(plan, width=100, color=False, host=""):
    """The graph as text: a tree per Feature, then what would unlock more work."""
    stories, final, claims = plan.stories, plan.final, plan.claims
    position = {n: i for i, n in enumerate(plan.order, 1)}
    open_ = {n: s for n, s in stories.items() if not s["closed"]}
    waits = {n: unsatisfied(s, stories) for n, s in open_.items()}
    shown = {n for n, s in open_.items() if _relevant(s) or n in claims}
    shown |= {d for n in shown for d in waits[n] if d in open_}

    def rank(n):
        return (0 if n in claims else position.get(n, float("inf")), n)

    def mark(n):
        if n in claims:
            return RUNNING
        if n in position:
            return str(position[n])
        return YOU if n in plan.reasons else WAITING

    def line(n, tree, notes):
        s = stories[n]
        m = mark(n)
        cell = "%4s  " % m
        if color:
            cell = "\033[%sm%s\033[0m" % (COLORS.get(m, "32"), cell)
        tags = [s["type"] or "", "p%d" % s["prio"] if s["prio"] is not None else "",
                s["state"] if s["state"] not in (None, "ready") else ""]
        tags = " ".join(t for t in tags if t)
        tail = "".join("  [%s]" % part for part in [tags] + notes if part)
        head = "%s%s#%d " % (tree, "PRD " if s["is_prd"] else "", n)
        title = _clean(s["title"])
        room = max(MIN_TITLE, width - 6 - len(head) - len(tail))
        if len(title) > room:
            title = title[:room - 1] + "…"
        return cell + head + title + tail

    def notes(n, above=None):
        s, found = stories[n], []
        # What a PRD puts on all its Stories is said once, on its own line.
        prd = open_.get(s.get("parent")) if not s["is_prd"] else None
        inherited = set(waits[prd["number"]]) if prd else set()
        if n in claims:
            found.append(holder_name(claims[n], host) + " is on it")
        elif s.get("parent") in claims and not prd:
            found.append("Feature held by " + holder_name(claims[s["parent"]], host))
        elif s["state"] == "awaiting-bench" and n in position and select.BENCH in claims:
            found.append("bench held by " + holder_name(claims[select.BENCH], host))
        if n in plan.reasons:
            later = n in position or n in claims
            found.append(("then " if later else "") + plan.reasons[n])
        if n in plan.cycles and not s["is_prd"]:
            found.append("dependency cycle")
        others = [d for d in waits[n] if d != above and d not in inherited]
        if others:
            found.append(("also after " if above else "after ") + _numbers(others))
        return found

    out = []
    if plan.halted_by:
        out += ["The Loop is halted by %s: nothing is picked until you clear needs-human."
                % _numbers(plan.halted_by), "The numbers are the order after that.", ""]

    elif plan.order and not plan.now:
        out += ["Nothing can start right now; the numbers are the order once the "
                "work under way is finished.", ""]

    sections = {}
    for n in shown:
        s = stories[n]
        if s["is_prd"]:
            sections.setdefault(n, [])
        else:
            sections.setdefault(s.get("parent"), []).append(n)
    if not sections:
        return "\n".join(out + ["No open Stories."])

    def section_key(prd):
        first = min((rank(n) for n in sections[prd]), default=(float("inf"), 0))
        return (first[0], prd or 0)

    for prd in sorted(sections, key=section_key):
        members = set(sections[prd])
        if prd is None:
            out.append("      Orphan Stories")
        elif prd in open_:
            out.append(line(prd, "", notes(prd)))
        else:
            title = _clean(stories[prd]["title"]) if prd in stories else ""
            out.append("      PRD #%d %s  [%s]" % (
                prd, title, "closed" if prd in stories else "not in the backlog"))
        # Each Story is drawn once: under the dependency that is met last.
        above = {n: max((d for d in waits[n] if d in members and d != n),
                        key=rank, default=None) for n in members}
        below = {}
        for n, parent in above.items():
            below.setdefault(parent, []).append(n)
        drawn = set()

        def draw(siblings, indent):
            siblings = sorted((n for n in siblings if n not in drawn), key=rank)
            drawn.update(siblings)
            for i, n in enumerate(siblings):
                last = i == len(siblings) - 1
                out.append(line(n, indent + ("└─ " if last else "├─ "),
                                notes(n, above[n])))
                draw(below.get(n, ()), indent + ("   " if last else "│  "))

        roots = below.get(None, [])
        # A cycle hangs from no root, so it is entered at its first Story.
        reached = set(roots)
        todo = list(roots)
        while len(reached) < len(members):
            while todo:
                for child in below.get(todo.pop(), ()):
                    if child not in reached:
                        reached.add(child)
                        todo.append(child)
            missing = members - reached
            if missing:
                entry = min(missing & plan.cycles or missing, key=rank)
                above[entry] = None
                roots.append(entry)
                reached.add(entry)
                todo.append(entry)
        draw(roots, "")
        out.append("")

    unlocks = sorted(plan.unlocks.items(), key=lambda item: (-len(item[1]), item[0]))
    if unlocks:
        out.append("To unlock more work:")
        for n, waiting in unlocks:
            later = " (once Ralph has built it)" if (
                n in position or n in claims) and not final[n]["is_prd"] else ""
            out.append("  #%d %s%s -> %s" % (n, plan.reasons[n], later,
                                             _numbers(sorted(waiting))))
        out.append("")
    if plan.cycles:
        out += ["Dependency cycle, so never picked: %s" % _numbers(
            sorted(n for n in plan.cycles if not stories[n]["is_prd"])), ""]
    hidden = len(open_) - len(shown)
    if hidden:
        out += ["%d other open issue%s without Ralph labels." % (
            hidden, "" if hidden == 1 else "s"), ""]
    out.append("number = pick order if each Story succeeds, one at a time; "
               "run = a Slot is on it; you = needs you; - = waits on others")
    return "\n".join(out)
