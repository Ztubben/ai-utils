"""Validate a GitHub issue against the canonical Ralph backlog story shape.

The ralph-story formatting skill (a specialization of `to-issues`) emits
stories as GitHub issues encoded in labels + body conventions (ADR-0002).
This is the pure checker for that shape: `validate_story` takes a story dict
shaped like `gh issue view --json number,title,labels,body` output and returns
a StoryResult carrying ok/errors and the normalized fields the selection
engine (US-004) will consume. No network, no side effects.

Canonical shape (ADR-0002, CONTEXT.md):
  - exactly one prio:N label (lower = higher priority)
  - a `Depends on:` body line (`None` or `#12, #34`)
  - a `Parent:` body line linking the story to its Feature's PRD issue
    (`Parent: #N`), or `Parent: None` for an Orphan Story
  - terminology standardized on HIL, never HITL
  - at most one `model:impl:<id>` and one `model:review:<id>` label -- the
    durable record of which exact model identities were assigned to the two
    roles (#46). They are optional (an unassigned story carries neither) and
    additive: they never replace or excuse the state:/type: vocabulary.
A PRD issue (carries the `prd` label) is not a story: it is exempt from the
state/type/acceptance/Parent rules and never selected for implementation,
but its own `Depends on:` list is surfaced for cross-Feature ordering.
A design-decision Blocker (carries `ready-for-human`) is not a third story
type: it is kept out of `state:ready` so the loop never picks it up, and is
exempt from the state/type/acceptance rules until a human reclassifies it.
Otherwise a workable story additionally requires:
  - exactly one state:* label (ready|in-progress|in-review|awaiting-bench|blocked)
  - exactly one type:* label (afk|hil)
  - a `## Acceptance Criteria` checklist with at least one `- [ ]` item
  - HIL stories also carry a `## Bench Test Procedure` section
  - no acceptance criterion waits on the pull request (#194): the agent ticks
    every box before one exists. An error on an AFK story, a warning on a HIL
    story, where a human may act on it (in the Bench Test Procedure).
"""
import json
import re
import sys

STATES = ("ready", "in-progress", "in-review", "awaiting-bench", "blocked")
TYPES = ("afk", "hil")
BLOCKER_LABEL = "ready-for-human"
PRD_LABEL = "prd"

# The durable model assignment (#46, PRD #42): one label per role carrying the
# *exact configured model identifier*, not the profile key. Profile keys are a
# configuration-local convenience and can be re-pointed; the identity is what
# makes a retry, a resume, or an audit reproducible. `ralph_models` owns
# resolving and persisting them; this module owns their shape on the story.
MODEL_ROLES = ("implementation", "review")
MODEL_LABEL_PREFIXES = {"implementation": "model:impl:",
                        "review": "model:review:"}


# Wording that makes a criterion depend on the pull request. A plain mention of
# one ("the orchestrator opens a PR") is not a dependency, and neither is code
# named after it ("the PR body builder", "the PR branch").
_PR = (r"(?:(?:the|this|that|its|a|an|draft|open|story|story['\u2019]s)\s+)*"
       r"(?:PR|pull[ -]request)\b")
_PR_DEPENDENT = re.compile(
    r"\battach(?:ed)?\b[^.;]*\b(?:on|with)\s+%(pr)s"
    r"|\b(?:in|to|into)\s+%(pr)s"
    r"(?!\s+(?:branch|head|base|(?:body|description)\s+(?:builder|renderer|parser)))"
    r"|\b(?:PR|pull[ -]request)(?:['\u2019]s)?\s+(?:body|description)\b"
    r"(?!\s+(?:builder|renderer|parser))" % {"pr": _PR}, re.IGNORECASE)
# Evidence "attached" with no destination can only mean the pull request. Anything
# else that is attached (a debugger, a handler), a condition ("when no photo is
# attached") and a feature ("a user can attach an image") are ordinary behavior.
# The article after the noun tells a verb apart: "logs an error", "reports a fault".
_EVIDENCE_NOUN = (r"\b(?:screen[ -]?shots?|photos?|pictures?|images?|videos?|recordings?"
                  r"|captures?|logs?|outputs?|traces?|reports?|results?|measurements?"
                  r"|evidence)\b(?!\s+(?:an?|the|no|that|every|each|all)\b)")
_SAME_CLAUSE = r"(?:(?!\b(?:when|if|unless|while|until|without|no|can|may)\b).)*"
_EVIDENCE_ATTACHED = re.compile(
    r"^%(clause)s%(noun)s%(clause)s\battached\b"
    r"(?=\s*(?:[^\w\s]|$)|\s+(?:and|as|for|from|with|by|before|after|here)\b)"
    r"|^attach\b(?:(?!\bto\b).)*%(noun)s(?!\s+to\b)"
    % {"clause": _SAME_CLAUSE, "noun": _EVIDENCE_NOUN}, re.IGNORECASE)
# Quoted wording is what a criterion talks about, not what it asks for.
_QUOTED = re.compile(r"`[^`]*`|\"[^\"]*\"|\u201c[^\u201d]*\u201d")


class StoryResult:
    def __init__(self, ok, errors, fields=None, warnings=None):
        self.ok = ok
        self.errors = errors
        self.fields = fields or {}
        # Worth telling the author, but never a reason to refuse the story.
        self.warnings = warnings or []


def _label_names(story):
    """Normalize `labels` to a list of names (accepts gh objects or strings)."""
    names = []
    for label in story.get("labels", []) or []:
        if isinstance(label, dict):
            name = label.get("name")
        else:
            name = label
        if name:
            names.append(name)
    return names


def _prefixed(names, prefix):
    return [n[len(prefix):] for n in names if n.startswith(prefix)]


def _has_section(body, heading):
    """True if the body has a `## <heading>` markdown section header."""
    pattern = r"^\s*#{1,6}\s+%s\s*$" % re.escape(heading)
    return re.search(pattern, body, re.MULTILINE) is not None


def _acceptance_criteria(body):
    """The checkbox items under `## Acceptance Criteria`, wrapped lines joined."""
    criteria, level, item = [], 0, False
    for line in body.splitlines():
        heading = re.match(r"\s*(#{1,6})\s+(.*?)\s*$", line)
        if heading:
            item = False
            depth, text = len(heading.group(1)), heading.group(2)
            if text == "Acceptance Criteria":
                level = depth
            elif depth <= level or text == "Bench Test Procedure":
                level = 0
            continue
        if not level:
            continue
        box = re.match(r"\s*[-*+]\s+\[[ xX]\]\s+(.*?)\s*$", line)
        if box:
            criteria.append(box.group(1))
            item = True
        elif not line.strip():
            item = False
        elif item:
            criteria[-1] += " " + line.strip()
    return criteria


def _pr_dependent_criteria(body):
    """The acceptance criteria that cannot be met before a pull request exists."""
    def depends(criterion):
        text = _QUOTED.sub("``", criterion)
        return _PR_DEPENDENT.search(text) or _EVIDENCE_ATTACHED.search(text)

    return [c for c in _acceptance_criteria(body) if depends(c)]


def _parse_depends_on(body):
    """Return (found, [issue numbers]) from a `Depends on:` line."""
    match = re.search(r"^\s*Depends on:\s*(.*)$", body, re.MULTILINE | re.IGNORECASE)
    if not match:
        return False, []
    return True, [int(n) for n in re.findall(r"#(\d+)", match.group(1))]


def _parse_parent(body):
    """Return (found, parent issue number or None) from a `Parent:` line.

    `Parent: #N` links a story to its Feature's PRD issue; `Parent: None`
    marks an Orphan Story (ADR-0002).
    """
    match = re.search(r"^\s*Parent:\s*(.*)$", body, re.MULTILINE | re.IGNORECASE)
    if not match:
        return False, None
    number = re.search(r"#(\d+)", match.group(1))
    return True, int(number.group(1)) if number else None


def model_label(role, model):
    """The assignment label recording `model` as the identity running `role`."""
    return MODEL_LABEL_PREFIXES[role] + model


def model_assignment(story):
    """Return ({role: assigned model identity or None}, errors).

    A role is assigned when exactly one of its labels is present. Two labels for
    one role is an ambiguous assignment -- refusing beats silently picking one,
    because the whole point of the label is to be the single durable answer to
    "which model is this story's implementation agent?".
    """
    names = _label_names(story)
    assignment, errors = {}, []
    for role in MODEL_ROLES:
        prefix = MODEL_LABEL_PREFIXES[role]
        found = [n[len(prefix):].strip() for n in names if n.startswith(prefix)]
        found = [f for f in found if f]
        if len(found) > 1:
            errors.append(
                "labels: at most one %s label is allowed (found %s)"
                % (prefix, ", ".join(prefix + f for f in sorted(found))))
            assignment[role] = None
        else:
            assignment[role] = found[0] if found else None
    return assignment, errors


def validate_story(story):
    errors, warnings = [], []
    names = _label_names(story)
    body = story.get("body") or ""

    states = _prefixed(names, "state:")
    types = _prefixed(names, "type:")
    prios = _prefixed(names, "prio:")
    is_blocker = BLOCKER_LABEL in names
    is_prd = PRD_LABEL in names

    # --- rules common to every story --------------------------------------
    # prio is optional: a story may carry zero or one prio:N label. With none,
    # prio is None and the selection engine sorts it as lowest priority -- it
    # falls back to FIFO by issue number. Authors add prio:N only to jump the
    # queue (ADR-0002). More than one, or a non-numeric prio:, is still an error.
    if len(prios) > 1:
        errors.append("labels: at most one prio:N label is allowed (lower = higher priority)")
    elif prios and not prios[0].isdigit():
        errors.append("labels: a prio: label must be numeric (prio:N, lower = higher priority)")
    prio = int(prios[0]) if len(prios) == 1 and prios[0].isdigit() else None

    models, model_errors = model_assignment(story)
    errors.extend(model_errors)

    if "HITL" in body or "HITL" in (story.get("title") or ""):
        errors.append("terminology: use HIL, not HITL")

    depends_found, depends_on = _parse_depends_on(body)
    if not depends_found:
        errors.append("body: a `Depends on:` line is required (use `Depends on: None`)")

    parent_found, parent = _parse_parent(body)
    if not is_prd and not parent_found:
        errors.append(
            "body: a `Parent:` line is required (use `Parent: #N` for the Feature's "
            "PRD issue, or `Parent: None` for an Orphan Story)")

    state = states[0] if len(states) == 1 else None

    if is_prd:
        # A PRD issue is not a story (ADR-0002): it is exempt from the
        # state/type/acceptance rules and never selected for implementation.
        # Its `Depends on:` list still matters for cross-Feature ordering.
        pass
    elif is_blocker:
        # A design-decision Blocker is kept out of state:ready so the loop
        # never selects it; it is exempt from the type/acceptance rules.
        if "ready" in states:
            errors.append("blocker: a `ready-for-human` story must not carry state:ready")
    else:
        if len(states) != 1 or states[0] not in STATES:
            errors.append(
                "labels: exactly one state:* label is required (%s)" % "|".join(STATES))
        if len(types) != 1 or types[0] not in TYPES:
            errors.append(
                "labels: exactly one type:* label is required (%s)" % "|".join(TYPES))

        has_acceptance = _has_section(body, "Acceptance Criteria") and "- [ ]" in body
        if not has_acceptance:
            errors.append(
                "body: a `## Acceptance Criteria` checklist with at least one `- [ ]` item is required")

        if types == ["hil"] and not _has_section(body, "Bench Test Procedure"):
            errors.append(
                "body: a HIL story requires a `## Bench Test Procedure` section")

        if types in (["afk"], ["hil"]):
            is_hil = types == ["hil"]
            for criterion in _pr_dependent_criteria(body):
                (warnings if is_hil else errors).append(
                    "body: acceptance criterion depends on the pull request, "
                    "which does not exist until the story is green: %r (%s)"
                    % (criterion,
                       "a step for a human belongs in the Bench Test Procedure"
                       if is_hil else
                       "ask for files committed under the Evidence folder instead"))

    fields = {
        "number": story.get("number"),
        "title": story.get("title"),
        "state": state,
        "type": types[0] if len(types) == 1 else None,
        "prio": prio,
        "depends_on": depends_on,
        "parent": parent,
        "is_blocker": is_blocker,
        "is_prd": is_prd,
        "has_bench": _has_section(body, "Bench Test Procedure"),
        "models": models,
    }
    return StoryResult(not errors, errors, fields, warnings)


def _load(path):
    if path == "-":
        return json.load(sys.stdin)
    with open(path) as fh:
        return json.load(fh)


def main(argv):
    if not argv:
        sys.stderr.write("usage: ralph_story.py <story.json | ->\n")
        return 2
    try:
        story = _load(argv[0])
    except (OSError, ValueError) as exc:
        sys.stderr.write("ralph: could not read story: %s\n" % exc)
        return 2
    result = validate_story(story)
    label = story.get("number")
    ident = "#%s" % label if label else argv[0]
    for warning in result.warnings:
        sys.stderr.write("WARNING: %s: %s\n" % (ident, warning))
    if result.ok:
        f = result.fields
        if f["is_prd"]:
            kind = "prd"
        elif f["is_blocker"]:
            kind = "blocker"
        else:
            kind = f["type"] or "?"
        print("OK: %s [%s] prio:%s depends_on:%s"
              % (ident, kind, f["prio"], f["depends_on"] or "none"))
        return 0
    sys.stderr.write("INVALID: %s\n" % ident)
    for err in result.errors:
        sys.stderr.write("  - %s\n" % err)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
