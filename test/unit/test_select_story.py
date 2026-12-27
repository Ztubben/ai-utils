"""Unit tests for the pure story-selection engine (US-004, ADR-0002).

Selection is a pure function over a normalized backlog: it decides the next
action Ralph should take (resume #N / start #N / no-work / halt) and changes
nothing. Stories are fed in `gh issue view --json` shape and normalized before
selection, exactly as `ralph --dry-run` will feed the live backlog.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
LIB_DIR = os.path.join(REPO_ROOT, "lib")
BACKLOGS = os.path.join(REPO_ROOT, "test", "fixtures", "backlogs")
RALPH = os.path.join(REPO_ROOT, "bin", "ralph")

sys.path.insert(0, LIB_DIR)
import ralph_bench  # noqa: E402
import ralph_select  # noqa: E402


def story(number, state=None, type_=None, prio=1, depends=None, closed=False,
          blocker=False, needs_human=False, bench=False, parent=None, prd=False):
    """Build a story in `gh issue --json number,title,labels,body,state` shape."""
    labels = []
    if state:
        labels.append("state:" + state)
    if type_:
        labels.append("type:" + type_)
    if prio is not None:
        labels.append("prio:%d" % prio)
    if blocker:
        labels.append("ready-for-human")
    if needs_human:
        labels.append("needs-human")
    if prd:
        labels.append("prd")
    body = "## Acceptance Criteria\n- [ ] do the thing\n"
    if bench:
        body += "\n## Bench Test Procedure\n1. flash and observe\n"
    dep_str = ", ".join("#%d" % d for d in depends) if depends else "None"
    parent_str = "#%d" % parent if parent is not None else "None"
    body += "\nParent: %s\nDepends on: %s\n" % (parent_str, dep_str)
    return {
        "number": number,
        "title": "S%d" % number,
        "labels": [{"name": n} for n in labels],
        "body": body,
        "state": "CLOSED" if closed else "OPEN",
    }


def action_for(*stories):
    return ralph_select.next_action(list(stories))


class ResumeFirst(unittest.TestCase):
    def test_caller_supplied_claims_skip_ready_and_active_stories(self):
        for state in ("ready", "in-progress", "in-review"):
            with self.subTest(state=state):
                backlog = [story(1, state=state, type_="afk"),
                           story(2, state="ready", type_="afk")]
                action = ralph_select.next_action(backlog, claimed={1})
                self.assertEqual((action.kind, action.number), (ralph_select.START, 2))
                self.assertEqual(ralph_select.next_action(backlog).number, 1)

    def test_a_claimed_prd_holds_back_its_feature_and_selection_goes_elsewhere(self):
        # One Slot per Feature (#141): another holder has PRD #10's Claim, so
        # neither of its Stories is offered -- resumed or started -- and the
        # next eligible Story of another Feature or an Orphan Story is.
        for state in ("ready", "in-progress", "in-review"):
            with self.subTest(state=state):
                backlog = [story(10, prio=None, prd=True),
                           story(11, state=state, type_="afk", prio=1, parent=10),
                           story(12, state="ready", type_="afk", prio=1, parent=10),
                           story(21, state="ready", type_="afk", prio=2, parent=20),
                           story(3, state="ready", type_="afk", prio=3)]
                action = ralph_select.next_action(backlog, claimed={10})
                self.assertEqual((action.kind, action.number), (ralph_select.START, 21))
                action = ralph_select.next_action(backlog, claimed={10, 21})
                self.assertEqual((action.kind, action.number), (ralph_select.START, 3))
                self.assertEqual(ralph_select.next_action(backlog).number, 11)

    def test_an_unclaimed_prd_leaves_sibling_stories_selectable(self):
        # Without exclusivity no Story's unit takes its PRD's Claim, so a
        # Slot holding only #11 leaves #12 open to the next Slot.
        backlog = [story(10, prio=None, prd=True),
                   story(11, state="in-progress", type_="afk", prio=1, parent=10),
                   story(12, state="ready", type_="afk", prio=1, parent=10)]
        action = ralph_select.next_action(backlog, claimed={11})
        self.assertEqual((action.kind, action.number), (ralph_select.START, 12))

    def test_in_review_is_resumed_before_any_ready_scan(self):
        act = action_for(
            story(1, state="ready", type_="afk", prio=1),
            story(48, state="in-review", type_="afk", prio=9),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.RESUME, 48))

    def test_in_review_is_active_work_not_a_fresh_start(self):
        act = action_for(
            story(48, state="in-review", type_="afk", prio=1),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.RESUME, 48))

    def test_in_progress_is_chosen_before_any_ready_scan(self):
        act = action_for(
            story(1, state="ready", type_="afk", prio=1),
            story(2, state="in-progress", type_="afk", prio=9),
        )
        self.assertEqual(act.kind, ralph_select.RESUME)
        self.assertEqual(act.number, 2)

    def test_lowest_prio_then_number_among_in_progress(self):
        act = action_for(
            story(5, state="in-progress", type_="afk", prio=2),
            story(2, state="in-progress", type_="afk", prio=1),
            story(3, state="in-progress", type_="afk", prio=1),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.RESUME, 2))


class Ordering(unittest.TestCase):
    def test_lower_prio_number_wins(self):
        act = action_for(
            story(3, state="ready", type_="afk", prio=2),
            story(1, state="ready", type_="afk", prio=1),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 1))

    def test_tie_breaks_on_lowest_issue_number_fifo(self):
        act = action_for(
            story(7, state="ready", type_="afk", prio=1),
            story(4, state="ready", type_="afk", prio=1),
        )
        self.assertEqual(act.number, 4)

    def test_afk_beats_hil_on_priority_tie_despite_higher_number(self):
        # Amended ADR-0002: within the same prio:N the ordering key ranks
        # type:afk before type:hil, then falls back to issue-number FIFO.
        act = action_for(
            story(3, state="ready", type_="hil", prio=1, bench=True),
            story(8, state="ready", type_="afk", prio=1),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 8))

    def test_afk_beats_hil_among_prioless_stories(self):
        act = action_for(
            story(3, state="ready", type_="hil", prio=None, bench=True),
            story(8, state="ready", type_="afk", prio=None),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 8))

    def test_explicit_prio_still_dominates_type_rank(self):
        # A prio:1 HIL story beats a prio-less AFK story: the type rank only
        # breaks exact priority ties, it never overrides an encoded prio:N.
        act = action_for(
            story(1, state="ready", type_="afk", prio=None),
            story(2, state="ready", type_="hil", prio=1, bench=True),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))

    def test_fifo_preserved_within_same_prio_and_type(self):
        act = action_for(
            story(9, state="ready", type_="hil", prio=1, bench=True),
            story(5, state="ready", type_="hil", prio=1, bench=True),
        )
        self.assertEqual(act.number, 5)

    def test_story_without_prio_sorts_behind_prioritized_ones(self):
        # prio is optional: a no-prio story (prio=None -> +inf) loses to any
        # story that carries a prio:N, regardless of issue number.
        act = action_for(
            story(1, state="ready", type_="afk", prio=None),  # lower number...
            story(9, state="ready", type_="afk", prio=5),      # ...but this wins
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 9))

    def test_prioless_stories_fall_back_to_fifo_among_themselves(self):
        act = action_for(
            story(7, state="ready", type_="afk", prio=None),
            story(4, state="ready", type_="afk", prio=None),
        )
        self.assertEqual(act.number, 4)

    def test_blocked_state_is_skipped(self):
        act = action_for(
            story(1, state="blocked", type_="afk", prio=1),
            story(2, state="ready", type_="afk", prio=2),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))

    def test_design_decision_blocker_is_skipped(self):
        act = action_for(
            story(1, blocker=True, prio=1),  # ready-for-human, no state:ready
            story(2, state="ready", type_="afk", prio=2),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))


class Dependencies(unittest.TestCase):
    def test_afk_dependency_still_open_blocks_selection(self):
        # #2 has the better prio but depends on an unmerged (open) AFK story.
        act = action_for(
            story(1, state="ready", type_="afk", prio=9),
            story(2, state="ready", type_="afk", prio=1, depends=[1]),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 1))

    def test_afk_dependency_merged_closed_is_satisfied(self):
        act = action_for(
            story(1, state="ready", type_="afk", prio=9, closed=True),
            story(2, state="ready", type_="afk", prio=1, depends=[1]),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))

    def test_hil_dependency_awaiting_bench_is_not_satisfied(self):
        # A HIL dep is satisfied only once bench-verified (closed); awaiting-bench
        # is still open, so the dependent is never selected.
        act = action_for(
            story(1, state="awaiting-bench", type_="hil", prio=1, bench=True),
            story(2, state="ready", type_="afk", prio=2, depends=[1]),
        )
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_hil_dependency_bench_verified_closed_is_satisfied(self):
        act = action_for(
            story(1, state="awaiting-bench", type_="hil", prio=1, bench=True, closed=True),
            story(2, state="ready", type_="afk", prio=2, depends=[1]),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))

    def test_dependency_absent_from_backlog_is_treated_as_done(self):
        act = action_for(story(2, state="ready", type_="afk", prio=1, depends=[99]))
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))


class PrdNeverSelected(unittest.TestCase):
    def test_ready_prd_is_never_started(self):
        # A prd-labeled issue is not a story (ADR-0002): even carrying
        # state:ready it must never come back as a start action.
        act = action_for(story(10, state="ready", prio=1, prd=True))
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_in_progress_prd_is_never_resumed(self):
        act = action_for(
            story(10, state="in-progress", prio=1, prd=True),
            story(2, state="ready", type_="afk", prio=2),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))

    def test_ready_prd_does_not_shadow_a_ready_story(self):
        act = action_for(
            story(10, state="ready", prio=1, prd=True),
            story(2, state="ready", type_="afk", prio=2),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))


class InheritedPrdDependencies(unittest.TestCase):
    def test_feature_story_ineligible_while_its_prd_dep_is_open(self):
        # PRD #10 depends on PRD #5 (cross-Feature ordering); story #11 of
        # Feature #10 inherits that unsatisfied edge and stays ineligible.
        act = action_for(
            story(5, prio=None, prd=True),
            story(10, prio=None, prd=True, depends=[5]),
            story(11, state="ready", type_="afk", prio=1, parent=10),
        )
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_feature_story_eligible_once_prd_dep_closes(self):
        act = action_for(
            story(5, prio=None, prd=True, closed=True),
            story(10, prio=None, prd=True, depends=[5]),
            story(11, state="ready", type_="afk", prio=1, parent=10),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 11))


class DependencyReachability(unittest.TestCase):
    def test_closed_same_feature_dep_is_satisfied(self):
        act = action_for(
            story(12, state="ready", type_="afk", prio=9, parent=10, closed=True),
            story(13, state="ready", type_="afk", prio=1, parent=10, depends=[12]),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 13))

    def test_closed_dep_on_another_features_story_is_never_satisfied(self):
        # #12 is closed on Feature #10's unmerged feature branch: its code is
        # unreachable from Feature #20, so the edge is never satisfied.
        act = action_for(
            story(12, state="ready", type_="afk", prio=9, parent=10, closed=True),
            story(21, state="ready", type_="afk", prio=1, parent=20, depends=[12]),
        )
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_orphan_depending_on_a_feature_story_is_never_satisfied(self):
        act = action_for(
            story(12, state="ready", type_="afk", prio=9, parent=10, closed=True),
            story(3, state="ready", type_="afk", prio=1, depends=[12]),
        )
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_orphan_depending_on_a_closed_orphan_is_satisfied(self):
        act = action_for(
            story(4, state="ready", type_="afk", prio=9, closed=True),
            story(3, state="ready", type_="afk", prio=1, depends=[4]),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 3))

    def test_dep_on_a_closed_prd_is_satisfied(self):
        # A closed PRD means the whole Feature merged into the base branch
        # (CONTEXT.md), so any story may depend on it closed-means-satisfied.
        act = action_for(
            story(10, prio=None, prd=True, closed=True),
            story(3, state="ready", type_="afk", prio=1, depends=[10]),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 3))

    def test_dep_on_an_open_prd_is_not_satisfied(self):
        act = action_for(
            story(10, prio=None, prd=True),
            story(3, state="ready", type_="afk", prio=1, depends=[10]),
        )
        self.assertEqual(act.kind, ralph_select.NO_WORK)


class FeatureCompletionScan(unittest.TestCase):
    """PRDs eligible for the Feature completion pass (ADR-0006): the issue
    carries `prd` and `state:ready`, at least one story names it as Parent:,
    and every such story is closed."""

    def scan(self, *stories):
        return ralph_select.ready_features(list(stories))

    def test_ready_prd_with_all_stories_closed_is_reported(self):
        eligible = self.scan(
            story(10, state="ready", prio=None, prd=True),
            story(11, state="ready", type_="afk", prio=1, parent=10, closed=True),
            story(12, state="ready", type_="hil", prio=1, parent=10, closed=True, bench=True),
        )
        self.assertEqual(eligible, [10])

    def test_prd_lacking_state_ready_is_never_reported(self):
        # Story breakdown not finished: even with every story closed, a PRD
        # without state:ready must not enter the completion pass.
        eligible = self.scan(
            story(10, state="in-progress", prio=None, prd=True),
            story(11, state="ready", type_="afk", prio=1, parent=10, closed=True),
        )
        self.assertEqual(eligible, [])

    def test_prd_without_any_state_label_is_never_reported(self):
        eligible = self.scan(
            story(10, prio=None, prd=True),
            story(11, state="ready", type_="afk", prio=1, parent=10, closed=True),
        )
        self.assertEqual(eligible, [])

    def test_prd_with_zero_stories_is_never_reported(self):
        eligible = self.scan(story(10, state="ready", prio=None, prd=True))
        self.assertEqual(eligible, [])

    def test_prd_with_an_open_story_is_never_reported(self):
        eligible = self.scan(
            story(10, state="ready", prio=None, prd=True),
            story(11, state="ready", type_="afk", prio=1, parent=10, closed=True),
            story(12, state="ready", type_="afk", prio=1, parent=10),
        )
        self.assertEqual(eligible, [])

    def test_closed_prd_is_never_reported(self):
        # A closed PRD means the Feature already merged into base
        # (CONTEXT.md): the completion pass must not pick it up again.
        eligible = self.scan(
            story(10, state="ready", prio=None, prd=True, closed=True),
            story(11, state="ready", type_="afk", prio=1, parent=10, closed=True),
        )
        self.assertEqual(eligible, [])

    def test_multiple_eligible_prds_are_reported_ascending(self):
        eligible = self.scan(
            story(20, state="ready", prio=None, prd=True),
            story(21, state="ready", type_="afk", prio=1, parent=20, closed=True),
            story(10, state="ready", prio=None, prd=True),
            story(11, state="ready", type_="afk", prio=1, parent=10, closed=True),
        )
        self.assertEqual(eligible, [10, 20])


class BlockedStoryScan(unittest.TestCase):
    """The Stories a human may have arbitrated since the last tick (#58).

    A blocked Story is never *selected* -- that is what blocked means -- so the
    tick needs its own way to find the ones whose pull request may now carry a
    human's Approve or Request changes.
    """

    def test_it_lists_every_open_blocked_story(self):
        numbers = ralph_select.blocked_stories([
            story(1, "blocked", "afk"), story(2, "ready", "afk"),
            story(3, "blocked", "hil")])

        self.assertEqual(numbers, [1, 3])

    def test_a_closed_blocked_story_is_finished_with(self):
        self.assertEqual(ralph_select.blocked_stories(
            [story(1, "blocked", "afk", closed=True)]), [])

    def test_a_prd_is_not_a_story_to_arbitrate(self):
        self.assertEqual(ralph_select.blocked_stories(
            [story(9, "blocked", prd=True)]), [])

    def test_the_cli_prints_them_one_per_line(self):
        backlog = json.dumps([story(1, "blocked", "afk"),
                              story(2, "ready", "afk")])
        proc = subprocess.run([RALPH, "--blocked-stories", "-"],
                              cwd=REPO_ROOT, input=backlog.encode(),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

        self.assertEqual(proc.returncode, 0, proc.stdout.decode())
        self.assertEqual(proc.stdout.decode().split(), ["1"])


class CliReadyFeatures(unittest.TestCase):
    def _run(self, path):
        return subprocess.run(
            [RALPH, "--ready-features", path],
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def test_prints_eligible_prd_numbers_one_per_line(self):
        proc = self._run(os.path.join(BACKLOGS, "features.json"))
        self.assertEqual(proc.returncode, 0, proc.stdout.decode())
        self.assertEqual(proc.stdout.decode().split(), ["10"])

    def test_prints_nothing_for_a_backlog_with_no_eligible_feature(self):
        proc = self._run(os.path.join(BACKLOGS, "empty.json"))
        self.assertEqual(proc.returncode, 0, proc.stdout.decode())
        self.assertEqual(proc.stdout.decode().strip(), "")


class NoWorkAndHalt(unittest.TestCase):
    def test_empty_backlog_is_no_work(self):
        self.assertEqual(action_for().kind, ralph_select.NO_WORK)

    def test_all_blocked_backlog_is_no_work(self):
        act = action_for(
            story(1, state="blocked", type_="afk", prio=1),
            story(2, state="blocked", type_="hil", prio=2, bench=True),
        )
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_closed_stories_are_ignored(self):
        act = action_for(story(1, state="ready", type_="afk", prio=1, closed=True))
        self.assertEqual(action_for(story(1, state="ready", type_="afk", prio=1, closed=True)).kind,
                         ralph_select.NO_WORK)
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_needs_human_label_halts_the_loop(self):
        # On a blocked story it is the circuit breaker's mark.
        act = action_for(
            story(1, state="ready", type_="afk", prio=1),
            story(2, state="blocked", type_="afk", prio=2, needs_human=True),
        )
        self.assertEqual(act.kind, ralph_select.HALT)


class ParkedOnAHuman(unittest.TestCase):
    """#114: needs-human on a story that is not blocked parks that story only."""

    def test_a_parked_story_is_not_resumed_and_does_not_halt(self):
        act = action_for(
            story(1, state="in-progress", type_="afk", prio=1, needs_human=True),
            story(2, state="ready", type_="afk", prio=2),
        )
        self.assertEqual((act.kind, act.number), (ralph_select.START, 2))

    def test_a_parked_story_is_not_started(self):
        act = action_for(story(1, state="ready", type_="afk", prio=1, needs_human=True))
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_a_parked_review_is_not_resumed(self):
        act = action_for(story(1, state="in-review", type_="afk", prio=1, needs_human=True))
        self.assertEqual(act.kind, ralph_select.NO_WORK)

    def test_removing_the_label_resumes_it_where_it_stopped(self):
        act = action_for(story(1, state="in-progress", type_="afk", prio=1),
                         story(2, state="ready", type_="afk", prio=2))
        self.assertEqual((act.kind, act.number), (ralph_select.RESUME, 1))

    def test_a_dependent_of_a_parked_story_still_waits(self):
        act = action_for(
            story(1, state="in-progress", type_="afk", prio=1, needs_human=True),
            story(2, state="ready", type_="afk", prio=2, depends=[1]),
        )
        self.assertEqual(act.kind, ralph_select.NO_WORK)


class PureOverNormalizedList(unittest.TestCase):
    def test_select_next_operates_on_a_normalized_list(self):
        raw = [
            story(1, state="ready", type_="afk", prio=2),
            story(2, state="in-progress", type_="afk", prio=5),
        ]
        normalized = ralph_select.normalize(raw)
        # normalize is pure: fields the engine needs, no gh objects left.
        self.assertEqual(normalized[1]["state"], "in-progress")
        self.assertFalse(normalized[1]["closed"])
        act = ralph_select.select_next(normalized)
        self.assertEqual((act.kind, act.number), (ralph_select.RESUME, 2))

    def test_normalize_carries_parent_and_is_prd(self):
        raw = [
            story(10, state="ready", prio=None, prd=True),
            story(11, state="ready", type_="afk", prio=1, parent=10),
            story(3, state="ready", type_="afk", prio=1),
        ]
        normalized = ralph_select.normalize(raw)
        self.assertTrue(normalized[0]["is_prd"])
        self.assertEqual(normalized[1]["parent"], 10)
        self.assertFalse(normalized[1]["is_prd"])
        self.assertIsNone(normalized[2]["parent"])


class CliDryRun(unittest.TestCase):
    def _run(self, path):
        return subprocess.run(
            [RALPH, "--dry-run", path],
            cwd=REPO_ROOT,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )

    def test_dry_run_prints_start_action_for_a_ready_backlog(self):
        proc = self._run(os.path.join(BACKLOGS, "ready.json"))
        self.assertEqual(proc.returncode, 0, proc.stdout.decode())
        self.assertEqual(proc.stdout.decode().strip(), "start #10")

    def test_dry_run_prints_no_work_for_empty_backlog(self):
        proc = self._run(os.path.join(BACKLOGS, "empty.json"))
        self.assertEqual(proc.returncode, 0, proc.stdout.decode())
        self.assertEqual(proc.stdout.decode().strip(), "no-work")


class AgentBenchVerification(unittest.TestCase):
    """#185: with `bench.verifier: agent` an awaiting-bench story is work."""

    AWAITING = dict(state="awaiting-bench", type_="hil", bench=True)

    def select(self, *stories, **kwargs):
        action = ralph_select.next_action(list(stories), **kwargs)
        return (action.kind, action.number)

    def test_selected_after_a_resume_and_before_a_start(self):
        waiting = story(5, prio=3, **self.AWAITING)
        ready = story(1, "ready", "afk")
        active = story(9, "in-progress", "afk", prio=9)
        self.assertEqual(self.select(waiting, ready, bench=True), ("bench", 5))
        self.assertEqual(self.select(waiting, ready, active, bench=True),
                         ("resume", 9))

    def test_a_human_verifier_leaves_selection_unchanged(self):
        waiting = story(5, **self.AWAITING)
        self.assertEqual(self.select(waiting), ("no-work", None))
        self.assertEqual(self.select(waiting, story(6, "ready", "afk")), ("start", 6))

    def test_parked_claimed_and_closed_stories_are_skipped(self):
        for waiting, claimed in (
                (story(5, needs_human=True, **self.AWAITING), ()),
                (story(5, closed=True, **self.AWAITING), ()),
                (story(5, **self.AWAITING), {5})):
            self.assertEqual(self.select(waiting, claimed=claimed, bench=True),
                             ("no-work", None))

    def test_a_held_bench_claim_leaves_the_rest_of_the_backlog(self):
        """#188: another Slot drives the bench, so only bench work waits."""
        waiting = story(5, prio=1, **self.AWAITING)
        ready = story(6, "ready", "afk")
        active = story(9, "in-progress", "afk", prio=9)
        held = {ralph_select.BENCH}
        self.assertEqual(self.select(waiting, claimed=held, bench=True),
                         ("no-work", None))
        self.assertEqual(self.select(waiting, ready, claimed=held, bench=True),
                         ("start", 6))
        self.assertEqual(self.select(waiting, ready, active, claimed=held, bench=True),
                         ("resume", 9))

    def test_a_story_whose_next_check_is_ahead_is_passed_over(self):
        early, late = story(5, **self.AWAITING), story(6, **self.AWAITING)
        ready = story(7, "ready", "afk")
        self.assertEqual(self.select(early, late, ready, bench=True, not_due={5}),
                         ("bench", 6))
        self.assertEqual(self.select(early, late, ready, bench=True, not_due={5, 6}),
                         ("start", 7))

    @staticmethod
    def soaking(number, next_check):
        """An awaiting-bench story whose last Bench Report is `continuing`."""
        report = {"contract": "ralph-bench/v1", "anchor": "a" * 40, "verdict": "continuing",
                  "next_check": next_check, "summary": "Soaking.",
                  "steps": [{"step": 1, "result": "skipped", "evidence": "Running."}]}
        raw = story(number, state="awaiting-bench", type_="hil", bench=True)
        return dict(raw, comments=[
            {"body": body, "authorAssociation": "OWNER"} for body in
            ("Bench anchor: %s" % ("a" * 40), ralph_bench.report_comment(
                report, "m", ralph_bench.procedure(raw["body"])))])

    def test_comments_are_read_only_for_the_story_that_would_be_next(self):
        waiting = self.soaking(5, "2999-01-01T00:00:00Z")
        due = self.soaking(6, "2020-01-01T00:00:00Z")
        for backlog, bench, picked, read in (
                ([waiting, due, story(7, **self.AWAITING)], True, ("bench", 6), [5, 6]),
                ([waiting, story(8, "in-progress", "afk")], True, ("resume", 8), []),
                ([waiting, story(8, "ready", "afk")], False, ("start", 8), [])):
            asked = []

            def comments_of(raw):
                asked.append(raw["number"])
                return raw.get("comments")
            action, _ = ralph_select.due_action(backlog, comments_of, bench=bench)
            self.assertEqual((action.kind, action.number), picked)
            self.assertEqual(asked, read)

    def test_a_story_whose_comments_cannot_be_read_does_not_stop_the_rest(self):
        def unreadable(raw):
            raise subprocess.CalledProcessError(1, "gh")
        action, notes = ralph_select.due_action(
            [story(5, **self.AWAITING), story(6, "ready", "afk")], unreadable, bench=True)
        self.assertEqual((action.kind, action.number), ("start", 6))
        self.assertIn("bench #5 is skipped", notes[0])

    def test_dry_run_says_when_a_bench_run_is_due(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".ralph.yml"), "w") as fh:
                fh.write("bench:\n  verifier: agent\n")
            env = {k: v for k, v in os.environ.items() if k != "RALPH_CONFIG"}
            proc = subprocess.run(
                [RALPH, "--dry-run", "-"], cwd=tmp, text=True, env=env, capture_output=True,
                input=json.dumps([self.soaking(5, "2999-01-01T00:00:00Z")]))
        # The Tick reads stdout, so the action stays alone there.
        self.assertEqual(proc.stdout, "no-work\n")
        self.assertEqual(proc.stderr,
                         "ralph: bench #5 is not due until 2999-01-01T00:00:00Z\n")

    def test_dry_run_reads_the_verifier_from_the_config(self):
        for verifier, printed in (("agent", "bench #5"), ("human", "no-work")):
            with tempfile.TemporaryDirectory() as tmp:
                with open(os.path.join(tmp, ".ralph.yml"), "w") as fh:
                    fh.write("bench:\n  verifier: %s\n" % verifier)
                env = {k: v for k, v in os.environ.items() if k != "RALPH_CONFIG"}
                proc = subprocess.run(
                    [RALPH, "--dry-run", "-"], cwd=tmp, text=True, env=env,
                    input=json.dumps([story(5, **self.AWAITING)]),
                    capture_output=True)
            self.assertEqual(proc.stdout.strip(), printed, proc.stderr)


if __name__ == "__main__":
    unittest.main()
