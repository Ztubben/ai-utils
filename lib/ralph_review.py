"""Ralph-managed pull-request identity.

Automated review is opt-in.  A pull request participates only when its body
contains the exact, versioned marker below; branch names, labels, and title
conventions are deliberately not sufficient because human pull requests may
share any of them.
"""

import json
import re

MANAGED_PR_MARKER = "<!-- ralph-managed-pr:v1 -->"

# A published review is also kept verbatim and machine-readable on the Story, so
# a later process -- the response round, a dispute, an audit -- recovers the
# findings exactly instead of parsing back the Markdown Ralph rendered. It lives
# on the Story issue rather than the pull request because Story comments are
# deliberately excluded from review bundles: a record here can never feed itself
# back into a later reviewer's context.
RESULT_MARKER_TEMPLATE = "<!-- ralph-review-result:v1 head=%s round=%s -->"

# The Implementation Agent's answer to one round, recorded the same way: the
# disposition of every open finding, keyed by its stable identifier, so the loop
# reads what happened instead of inferring it from replies.
RESPONSE_MARKER_TEMPLATE = "<!-- ralph-review-response:v1 head=%s round=%s -->"

# A human's Approve or Request changes, recorded the same way and keyed by the
# review it acted on.  Ralph must act on one native review exactly once -- twice
# would relaunch a model over feedback already answered -- and GitHub offers no
# "handled" flag, so the fact lives on the Story like every other loop fact.
ARBITRATION_MARKER_TEMPLATE = "<!-- ralph-human-arbitration:v1 review=%s -->"

_RECORD_PATTERN = (
    r"<!--\s*%s\s+head=(\S+)\s+round=(\S+)\s*-->\s*```json\s*(.*?)```")
_RESULT_PATTERN = re.compile(_RECORD_PATTERN % "ralph-review-result:v1",
                             re.DOTALL)
_RESPONSE_PATTERN = re.compile(_RECORD_PATTERN % "ralph-review-response:v1",
                               re.DOTALL)
_ARBITRATION_PATTERN = re.compile(
    r"<!--\s*ralph-human-arbitration:v1\s+review=(\S+)\s*-->\s*```json\s*(.*?)```",
    re.DOTALL)

# A published review stamps the exact commit it judged.  That stamp, carried on
# the pull request itself, is what makes "one review invocation per head" hold
# across ticks, machines, and a fresh clone: the answer lives where the review
# does, not in loop-local state that a re-clone would lose.
REVIEW_MARKER_TEMPLATE = "<!-- ralph-review:v1 head=%s -->"

# Every durable thing Ralph writes carries a marker opening with this prefix.
# That is what tells Ralph's own writing from a person's, and it has to, because
# author identity cannot: Ralph posts as the operator's own account.
RALPH_MARKER_PREFIX = "<!-- ralph-"

# The notices Ralph leaves on a pull request for a person to read -- the
# control-plane hold, the deadlock escalation.  They carry no machine-readable
# payload; the marker is there solely so a later read can tell they are Ralph's.
NOTICE_MARKER = "<!-- ralph-notice:v1 -->"

# What a person writes, alone on a line, to give a decision GitHub will not let
# them give: its review controls are closed to the author of a pull request, and
# Ralph opens every pull request as the operator's own account. They live here
# rather than with the logic that reads them because the notices that teach them
# are written in two other modules; `ralph_review_human` owns the rationale and
# the rules for when they count.
APPROVE_MARKER = "/approve"
REQUEST_CHANGES_MARKER = "/request-changes"


def is_ralph_authored(body):
    """Was this pull-request comment or review written by the loop itself?

    By marker, never by author: Ralph posts as the operator's account, so who
    wrote a body says nothing about which of the two it was.  The test is
    deliberately the whole marker family rather than one member -- a human
    decision is being read here, and mistaking one of Ralph's own notices for a
    person's Approve would release the very gate that notice exists to hold.
    """
    return RALPH_MARKER_PREFIX in (body or "")


def is_managed_pr(pr):
    """Return whether *pr* carries Ralph's durable review opt-in marker."""
    return MANAGED_PR_MARKER in ((pr or {}).get("body") or "")


def owned_by_ralph(head_ref, body, branching):
    """Whether a pull request is one of Ralph's: it carries the managed marker,
    or its head is a Story or Feature branch by the configured patterns.

    Only a pull request Ralph does not own may have its `ralph/model-review`
    status waived (ai-utils' own CI): a person reviews and merges it. The
    branch half keeps a Ralph pull request owned even with the marker edited
    out of its body.
    """
    if is_managed_pr({"body": body}):
        return True
    for key in ("branch_pattern", "feature_pattern"):
        prefix = (branching or {}).get(key, "").split("{", 1)[0]
        if prefix and (head_ref or "").startswith(prefix):
            return True
    return False


def review_marker(head):
    """The durable stamp identifying a Ralph review of exactly *head*."""
    return REVIEW_MARKER_TEMPLATE % head


def review_stamps(pr):
    """Every Ralph review on this pull request, as the head each one judged.

    A list, not a set: one commit can be judged more than once, because a
    dispute answers a round without changing any code.  The number of stamps is
    therefore the number of Negotiation Rounds this pull request has spent.
    """
    prefix, suffix = REVIEW_MARKER_TEMPLATE.split("%s")
    heads = []
    for review in (pr or {}).get("reviews") or []:
        for chunk in ((review or {}).get("body") or "").split(prefix)[1:]:
            if suffix in chunk:
                heads.append(chunk.split(suffix)[0].strip())
    return heads


def reviewed_heads(pr):
    """The commits this pull request already carries a Ralph review for."""
    return set(review_stamps(pr))


def rounds_reviewed(pr, head):
    """How many Ralph reviews have judged *head*."""
    return review_stamps(pr).count(head)


def rounds_answered(comments, head):
    """How many recorded responses answer a review of *head*."""
    return len(response_records(comments, head))


def needs_review(pr, comments=None):
    """Is a fresh Review Agent round owed for this pull request's head?

    A head is owed one when it has never been judged, and again once the
    Implementation Agent has answered the judgement it did get: a dispute
    changes no code, so the same commit has to be judged a second time -- this
    time against the durable discussion the dispute added -- for the reviewer
    to withdraw or uphold its finding.  Counting answers against reviews bounds
    that: one answer buys exactly one re-review, so a model that only ever
    disputes cannot spin the pull request through unlimited invocations.  A
    review carried onto this head by a base update counts as one given here.
    """
    head = (pr or {}).get("headRefOid")
    carried = bool((base_update(comments, head) or {}).get("review"))
    return (rounds_reviewed(pr, head) + carried
            <= rounds_answered(comments, head))


def _record(template, payload):
    return "%s\n\n```json\n%s\n```" % (
        template % (payload["head"], payload["round"]),
        json.dumps(payload, indent=2, sort_keys=True))


def _records(pattern, comments, head):
    """Every record matching *pattern* for *head*, oldest first.

    Comments are read newest-last, the order gh returns them in, so a later
    round's record follows an earlier one for the same head.
    """
    found = []
    for comment in comments or []:
        body = comment if isinstance(comment, str) else (comment or {}).get("body")
        for recorded_head, _round, payload in pattern.findall(body or ""):
            if recorded_head != head:
                continue
            try:
                found.append(json.loads(payload))
            except ValueError:
                continue
    return found


def _latest(pattern, comments, head):
    """The most recent record matching *pattern* for *head*, or None."""
    records = _records(pattern, comments, head)
    return records[-1] if records else None


def result_record(result):
    """The Story comment body that keeps a validated review result verbatim."""
    return _record(RESULT_MARKER_TEMPLATE, result)


def latest_result(comments, head):
    """The most recent recorded review result for *head*, or None."""
    return _latest(_RESULT_PATTERN, comments, head)


def response_record(response):
    """The Story comment body recording an answer to one round of findings."""
    return _record(RESPONSE_MARKER_TEMPLATE, response)


def latest_response(comments, head):
    """The most recent recorded response to the review of *head*, or None."""
    return _latest(_RESPONSE_PATTERN, comments, head)


def response_records(comments, head):
    """Every recorded response to a review of *head*, oldest first."""
    return _records(_RESPONSE_PATTERN, comments, head)


def result_records(comments, head):
    """Every recorded review result for *head*, oldest first."""
    return _records(_RESULT_PATTERN, comments, head)


def arbitration_record(payload):
    """The Story comment body recording what a human decided, and over what."""
    return "%s\n\n```json\n%s\n```" % (
        ARBITRATION_MARKER_TEMPLATE % payload["review"],
        json.dumps(payload, indent=2, sort_keys=True))


def arbitrations(comments):
    """Every human decision Ralph has already acted on, oldest first."""
    found = []
    for comment in comments or []:
        body = comment if isinstance(comment, str) else (comment or {}).get("body")
        for review_id, payload in _ARBITRATION_PATTERN.findall(body or ""):
            try:
                found.append(json.loads(payload))
            except ValueError:
                found.append({"review": review_id})
    return found


def arbitrated(comments, review_id):
    """Has Ralph already acted on this native review?"""
    return any(record.get("review") == review_id
               for record in arbitrations(comments))


# A change to Ralph's own control plane is held for a human even when every
# model gate is satisfied.  The hold is recorded per head so the notice is
# posted once, not on every poll of the review window.
CONTROL_PLANE_HOLD_TEMPLATE = "<!-- ralph-control-plane-hold:v1 head=%s -->"


def control_plane_hold_record(head, protected):
    """The Story comment recording that this head is held for a human."""
    return "%s\n\n```json\n%s\n```" % (
        CONTROL_PLANE_HOLD_TEMPLATE % head,
        json.dumps({"head": head, "protected": list(protected)}, indent=2,
                   sort_keys=True))


def control_plane_held(comments, head):
    """Has the control-plane notice already been posted for *head*?"""
    marker = CONTROL_PLANE_HOLD_TEMPLATE % head
    for comment in comments or []:
        body = comment if isinstance(comment, str) else (comment or {}).get("body")
        if marker in (body or ""):
            return True
    return False


# The one repair of a head whose CI finished red (#228). It rides in the comment
# that records the repair's Attempt, so a head never has one without the other.
CI_REPAIR_TEMPLATE = "<!-- ralph-ci-repair:v1 head=%s -->"


def ci_repair_marker(head):
    return CI_REPAIR_TEMPLATE % head


def ci_repaired(comments, head):
    """Has *head* already had its repair, on whichever Tick or Slot?"""
    marker = ci_repair_marker(head)
    return any(marker in ((comment if isinstance(comment, str)
                           else (comment or {}).get("body")) or "")
               for comment in comments or [])


# Ralph merged the base into a pull request's head (#168, ADR-0011).  The record
# says what of the old head's evidence still holds on the new one, and names the
# head each piece was originally given on.
BASE_UPDATE_TEMPLATE = "<!-- ralph-base-update:v1 head=%s -->"
_BASE_UPDATE_PATTERN = re.compile(
    r"<!--\s*ralph-base-update:v1\s+head=(\S+)\s*-->\s*```json\s*(.*?)```",
    re.DOTALL)


def record_json(payload):
    """*payload* as the JSON of a record that holds free text.

    A record ends at the first code fence, so no text may contain one.
    """
    return json.dumps(payload, indent=2, sort_keys=True).replace("`", "\\u0060")


def base_update_record(payload):
    """The Story comment recording one base update, keyed by the new head."""
    return "%s\n\n```json\n%s\n```" % (
        BASE_UPDATE_TEMPLATE % payload["head"], record_json(payload))


def _base_updates(comment):
    """Every base update recorded in one comment."""
    body = comment if isinstance(comment, str) else (comment or {}).get("body")
    found = []
    for _head, payload in _BASE_UPDATE_PATTERN.findall(body or ""):
        try:
            found.append(json.loads(payload))
        except ValueError:
            continue
    return found


def base_update(comments, head):
    """The base update that produced *head*, or None."""
    found = None
    for comment in comments or []:
        for record in _base_updates(comment):
            if record.get("head") == head:
                found = record
    return found


# The Implementation Agent was given its one attempt at the conflict between
# exactly these two commits (#219).  Recorded before the launch, so neither
# another Slot nor a crash can lead to a second one.
CONFLICT_ATTEMPT_TEMPLATE = "<!-- ralph-conflict-attempt:v1 head=%s base=%s -->"


def conflict_attempt_record(head, base, paths):
    """The Story comment recording that this pair of commits is being tried."""
    return "%s\n\n```json\n%s\n```" % (
        CONFLICT_ATTEMPT_TEMPLATE % (head, base),
        record_json({"head": head, "base": base, "paths": list(paths)}))


def conflict_attempted(comments, head, base):
    """Was this exact pair of commits already tried?"""
    marker = CONFLICT_ATTEMPT_TEMPLATE % (head, base)
    return any(marker in ((comment if isinstance(comment, str)
                           else (comment or {}).get("body")) or "")
               for comment in comments or [])


def resolutions(comments):
    """The base updates that resolved a conflict, oldest first."""
    return [record for comment in comments or []
            for record in _base_updates(comment) if record.get("conflict")]


def unapproved_resolutions(comments):
    """The resolutions of protected paths no human has approved yet (#219).

    An approval settles every resolution recorded before it, except those it was
    given too early to cover: one given on the head a resolution started from
    settles neither that one nor any after it.
    """
    pending = []
    for comment in comments or []:
        pending += [record for record in _base_updates(comment)
                    if (record.get("conflict") or {}).get("protected")]
        for decision in arbitrations([comment]):
            if decision.get("decision") == "APPROVED":
                uncovered = [index for index, record in enumerate(pending)
                             if record.get("from") == decision.get("head")]
                pending = pending[uncovered[0]:] if uncovered else []
    return pending


# The resolved head was pushed.  Its record is posted before the push, so that
# one cannot say when the resolution became visible; this one can.
RESOLUTION_PUBLISHED_TEMPLATE = "<!-- ralph-resolution-published:v1 head=%s -->"


def resolution_published_record(head):
    """The Story comment recording that a resolved head is now published."""
    return ("%s\nThe resolved conflict is pushed. An approval given before this "
            "does not cover it." % RESOLUTION_PUBLISHED_TEMPLATE % head)


def _published_at(record, later):
    """When *record*'s resolution is known to have been public, or None.

    *later* are the comments after the record.  A review of any head but the one
    the resolution started from proves it too: the note may have been lost, or
    the push refused and the conflict then resolved by a human.
    """
    marker = RESOLUTION_PUBLISHED_TEMPLATE % record["head"]
    for comment in later:
        if isinstance(comment, str):
            continue
        body = (comment or {}).get("body") or ""
        if marker in body or any(entry["head"] != record["from"]
                                 for entry in story_rounds([comment])):
            return comment.get("createdAt")
    return None


def head_when(comments, submitted_at, head):
    """The head a decision submitted at *submitted_at* can have been about.

    An attempt at a conflict takes minutes.  An approval given before its
    resolution was public is read only afterwards, and must not cover it.  What
    cannot be dated, or shares a second, counts as given before: a human is then
    asked once more.
    """
    comments = list(comments or [])
    for index, comment in enumerate(comments):
        for record in _base_updates(comment):
            if not record.get("conflict"):
                continue
            published = _published_at(record, comments[index + 1:])
            if not (submitted_at and published and submitted_at > published):
                return record["from"]
    return head


def owed_resolution_review(pr, comments):
    """Is this head a resolved conflict that no review has judged?"""
    head = (pr or {}).get("headRefOid")
    return (bool((base_update(comments, head) or {}).get("conflict"))
            and rounds_reviewed(pr, head) == 0)


def negotiation_history(comments):
    """Every recorded round of the negotiation, oldest first.

    Story comments are otherwise kept out of a review bundle -- Handoffs,
    Attempts and session notes live there.  These two record types are the
    exception because they *are* the negotiation: the findings a later round
    adjudicates and the answers given to them, recovered verbatim rather than
    parsed back out of the Markdown they were rendered into.
    """
    history = []
    for comment in comments or []:
        body = comment if isinstance(comment, str) else (comment or {}).get("body")
        for kind, pattern in (("review", _RESULT_PATTERN),
                              ("response", _RESPONSE_PATTERN)):
            for head, round_no, payload in pattern.findall(body or ""):
                try:
                    parsed = json.loads(payload)
                except ValueError:
                    continue
                history.append({"kind": kind, "head": head,
                                "round": round_no, "payload": parsed})
    return history


def story_rounds(comments):
    """Every Negotiation Round this Story has spent, oldest first.

    Read off the Story's own recorded review results rather than off a pull
    request's reviews.  The two agree once each Story owns its pull request,
    but reading the Story makes that agreement structural: a count taken from
    the pull request was, under the shared-pull-request topology, a count of
    the *Feature's* rounds, and a Feature's second Story inherited every round
    its predecessors had spent -- one deployment escalated a Story to a human
    at the round limit having never been reviewed once.
    """
    return [entry for entry in negotiation_history(comments)
            if entry["kind"] == "review"]


def rounds_spent(comments):
    """How many Negotiation Rounds this Story has spent.

    Rounds, not distinct heads: a disputed round is judged again at the same
    commit and costs an invocation just the same, so counting heads would make
    a round limit unreachable by a model that only ever disputes.  A human
    review records nothing here and so never advances the count.
    """
    return len(story_rounds(comments))


def since_arbitration(comments):
    """The Story's comments after its latest recorded human decision (#227).

    All of them when no human has decided anything.  A record that does not say
    what was decided is not a decision, so it hides nothing.
    """
    comments = list(comments or [])
    for index in range(len(comments) - 1, -1, -1):
        if any(record.get("decision") in ("APPROVED", "CHANGES_REQUESTED")
               for record in arbitrations([comments[index]])):
            return comments[index + 1:]
    return comments


def rounds_disputed(comments):
    """Rounds spent on the disagreement that is still open (#168, #227).

    What the round limit bounds.  Two things end a disagreement, and rounds
    before either are not charged to a later one.  A human's decision does,
    whichever way it went: a deadlock spends the whole budget, so without this
    the fix a Request changes asked for would escalate again unreviewed.  An
    approving review does too: a Story approved in its last round and then
    changed by a base update is owed a review, not an escalation with nothing
    unsettled to escalate.  Two models that keep disagreeing reset nothing.
    """
    spent = 0
    for entry in story_rounds(since_arbitration(comments)):
        verdict = entry["payload"].get("verdict")
        spent = spent + 1 if verdict == "request_changes" else 0
    return spent


def previous_findings(comments):
    """The findings of the most recently recorded review, whatever head it judged.

    These are what the next round adjudicates.  Read across heads rather than
    at one: an accepted finding moves the head, so the round that judges the
    fix must still be able to say what happened to the objection behind it.
    """
    reviews = [entry["payload"] for entry in negotiation_history(comments)
               if entry["kind"] == "review"]
    return list((reviews[-1] if reviews else {}).get("findings") or [])


def review_candidates(pull_requests):
    """Return only PRs that opted into automated review.

    Callers must filter before launching a Review Agent, making an unmarked PR
    consume no model invocation rather than merely rejecting it after launch.
    """
    return [pr for pr in (pull_requests or []) if is_managed_pr(pr)]
