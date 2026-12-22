"""The Criteria Mapping: which check exercises each acceptance criterion (#206).

The Implementation Agent commits ``criteria.yml`` in the Story's Evidence folder,
so the mapping exists before any pull request does.  It is rendered here once,
for the Story Pull Request and the review bundle alike, always as of one exact
commit.  It guides a reviewer and makes gaps visible; it decides nothing: CI and
the bench say what passed.  A malformed file is therefore reported in the
rendering, where the reviewer sees it, and never stops the Story.
"""
import os
import posixpath
import re
import sys
from urllib.parse import quote

import yaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ralph_config  # noqa: E402
import ralph_story  # noqa: E402

FILENAME = "criteria.yml"
HEADING = "## Criteria Mapping"
BEGIN = "<!-- ralph-criteria-mapping:v1 -->"
END = "<!-- /ralph-criteria-mapping -->"
KEYS = ("command", "ci", "evidence", "bench")
# Together with ralph_implementation.EVIDENCE_LIMIT this stays inside the 65,536
# characters GitHub allows a pull request body.
LIMIT = 20000

_SECTION = re.compile(r"\n*%s.*?%s" % (re.escape(BEGIN), re.escape(END)), re.DOTALL)


def folder_of(config):
    """The configured Evidence folder pattern, or the schema's default."""
    return (((config or {}).get("evidence") or {}).get("folder")
            or ralph_config.defaults()["evidence"]["folder"])


def mapping_path(pattern, number):
    return posixpath.join(
        posixpath.normpath(pattern.replace("{issue}", str(number))), FILENAME)


def _unmarked(text):
    """Text that cannot act on the pull request it is quoted in.

    A zero-width space breaks up what GitHub or Ralph would act on: an HTML
    comment (Ralph's markers), and the ``Refs #N`` a pull request is found by.
    """
    text = text.encode("utf-8", "replace").decode("utf-8")
    return re.sub(r"(<)(?=!--)|(Refs )(?=#\d)", "\\g<0>\u200b", text)


def _inert(text):
    """The same on one line, for text whose line breaks mean nothing."""
    return _unmarked(re.sub(r"\s*[\r\n]+\s*", " ", text).strip())


def _prose(text):
    """Criterion text: no mention, and no issue reference a merge would close."""
    return re.sub(r"[#@](?=\w)", "\\g<0>\u200b", _inert(text))


def _code(text):
    text = _inert(text)
    fence = "`" * (1 + max([len(run) for run in re.findall("`+", text)] or [0]))
    pad = " " if "`" in text else ""
    return fence + pad + text + pad + fence


def _command(text):
    """A command as its list item, a multiline one in a block with its own lines.

    Joining the lines would show the reviewer a different command. The block is
    one entry, so the length limit keeps or drops it whole.
    """
    lines = re.split(r"\r\n?|\n", _unmarked(text))
    if len(lines) == 1:
        return "   - Command: %s" % _code(text)
    fence = "`" * max([3] + [1 + len(run) for run in re.findall("`+", text)])
    return "\n".join(["   - Command:", ""] + [
        line and "     " + line for line in [fence] + lines + [fence]])


def _values(key, value):
    """The entry's values as a list of strings, or None when it is malformed."""
    if key == "bench" and value is True:
        return [""]
    values = value if isinstance(value, list) else [value]
    if values and all(isinstance(v, str) and v.strip() for v in values):
        return [v.strip() for v in values]
    return None


def parse(text, count, bench_allowed):
    """``({criterion number: {key: [values]}}, problems)`` from the file's text."""
    try:
        data = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        return {}, ["not readable as YAML: %s" % exc]
    criteria = data.get("criteria") if isinstance(data, dict) else None
    if not isinstance(criteria, dict):
        return {}, ["criteria: must map criterion numbers to their verification"]
    mapped, problems = {}, []
    for number, entry in criteria.items():
        where = "criteria/%s" % (number,)
        if (isinstance(number, bool) or not isinstance(number, int)
                or not 1 <= number <= count):
            problems.append("%s: the Story has no such criterion" % where)
            continue
        if not isinstance(entry, dict):
            problems.append("%s: must name one of %s" % (where, ", ".join(KEYS)))
            continue
        for key, value in entry.items():
            values = _values(key, value) if key in KEYS else None
            if key not in KEYS:
                problems.append("%s/%s: unknown; use one of %s"
                                % (where, key, ", ".join(KEYS)))
            elif values is None:
                problems.append("%s/%s: must be text, or a list of texts"
                                % (where, key))
            elif key == "bench" and not bench_allowed:
                problems.append("%s/bench: this is not a HIL Story, so nothing "
                                "waits on the bench" % where)
            else:
                mapped.setdefault(number, {})[key] = values
    return mapped, problems


def render(story, text, path, head, files, repository_url=""):
    """The mapping as Markdown, for the revision *head* whose files are *files*."""
    def link(target, view="blob"):
        if not repository_url:
            return _code(target)
        return "[%s](%s/%s/%s/%s)" % (_code(target), repository_url, view, head,
                                      quote(target, errors="replace"))

    def evidence(target):
        target = posixpath.normpath(target)
        if target in files:
            return link(target)
        if any(name.startswith(target + "/") for name in files):
            return link(target, "tree")
        return "%s is **not committed** at this revision" % _code(target)

    hil = "type:hil" in ralph_story._label_names(story)
    criteria = ralph_story._acceptance_criteria(story.get("body") or "")
    mapped, problems = parse(text, len(criteria), hil)
    lines = ["Where each acceptance criterion is verified, from %s at commit %s. "
             "This is a guide for review: CI and the bench decide what has passed."
             % (link(path), head), ""]
    if problems:
        lines += ["**Problems in the mapping file**", ""]
        lines += ["- %s" % _prose(problem) for problem in problems] + [""]
    for number, criterion in enumerate(criteria, 1):
        entry = mapped.get(number, {})
        lines.append("%d. %s" % (number, _prose(criterion)))
        lines += [_command(v) for v in entry.get("command", ())]
        lines += ["   - CI check: %s" % _code(v) for v in entry.get("ci", ())]
        lines += ["   - Evidence: %s" % evidence(v) for v in entry.get("evidence", ())]
        lines += ["   - **Pending bench verification**: Bench Test Procedure%s"
                  % (v and ", " + _prose(v)) for v in entry.get("bench", ())]
        if not entry:
            lines.append("   - **No verification recorded**")
    kept, size = [], 0
    for line in lines:
        size += len(line) + 1
        if size > LIMIT:
            kept += ["", "Cut here because it is too long; the rest is in %s."
                     % link(path)]
            break
        kept.append(line)
    return "\n".join(kept) + "\n"


def collect(story, commitish, pattern, git, repository_url):
    """The rendered mapping the Story committed as of *commitish*, or ``""``.

    Read from that commit, never from the checkout, which may be parked on
    another branch.  *git* runs a git command and returns its output, raising
    when it fails; *repository_url* is only called when there is a mapping.
    """
    path = mapping_path(pattern, story["number"])
    files = set(git(["ls-tree", "-r", "-z", "--name-only", "--full-tree",
                     commitish]).split("\0"))
    if path not in files:
        return ""
    head = git(["rev-parse", "--verify", commitish]).strip()
    return render(story, git(["show", "%s:%s" % (head, path)]), path, head,
                  files - {""}, repository_url())


def section(mapping):
    """The pull request body's own section, delimited so it can be replaced."""
    if not mapping:
        return ""
    return "\n\n%s\n%s\n\n%s\n%s" % (BEGIN, HEADING, mapping.strip(), END)


def with_section(body, mapping):
    """*body* showing exactly *mapping*, everything else in it untouched."""
    body, new = body or "", section(mapping)
    if _SECTION.search(body):
        return _SECTION.sub(lambda _: new, body, count=1)
    return body + new
