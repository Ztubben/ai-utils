"""The dependency graph of `ralph --dry-run`: pick order, reasons, drawing."""
import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_select_story import BACKLOGS, RALPH, story  # noqa: E402
import ralph_graph  # noqa: E402
import ralph_select  # noqa: E402


def plan(*stories, **kwargs):
    return ralph_graph.plan(ralph_select.normalize(list(stories)), **kwargs)


def draw(*stories, **kwargs):
    return ralph_graph.render(plan(*stories, **kwargs), width=120, host="here")


class PickOrder(unittest.TestCase):
    def test_follows_priority_and_dependencies(self):
        got = plan(story(1, "ready", "afk", prio=3), story(2, "ready", "afk", depends=[1]),
                   story(3, "ready", "afk", prio=2))
        self.assertEqual(got.order, [3, 1, 2])

    def test_first_pick_is_the_next_action(self):
        for name in sorted(os.listdir(BACKLOGS)):
            with open(os.path.join(BACKLOGS, name)) as fh:
                raw = json.load(fh)
            action = ralph_select.next_action(raw)
            got = ralph_graph.plan(ralph_select.normalize(raw))
            with self.subTest(name):
                if action.number is not None:
                    self.assertEqual(got.order[0], action.number)
                    self.assertTrue(got.now)

    def test_a_claimed_story_is_running_and_what_waits_for_it_comes_later(self):
        got = plan(story(1, "in-progress", "afk"), story(2, "ready", "afk", depends=[1]),
                   story(3, "ready", "afk", prio=5), claims={1: "here:2"})
        self.assertEqual(got.order, [3, 2])

    def test_only_waiting_on_running_work(self):
        backlog = [story(1, "in-progress", "afk"), story(2, "ready", "afk", depends=[1])]
        got = plan(*backlog, claims={1: "here:2"})
        self.assertEqual((got.order, got.now), ([2], False))
        self.assertIn("Nothing can start right now", draw(*backlog, claims={1: "here:2"}))

    def test_a_hil_story_stops_at_the_human_but_not_at_a_bench_agent(self):
        backlog = [story(1, "ready", "hil", bench=True), story(2, "ready", "afk", depends=[1])]
        human, agent = plan(*backlog), plan(*backlog, bench=True)
        self.assertEqual(human.order, [1])
        self.assertEqual(human.unlocks, {1: [2]})
        self.assertEqual((agent.order, agent.reasons), ([1, 2], {}))

    def test_a_finished_feature_unlocks_what_depends_on_its_prd(self):
        backlog = [story(10, "ready", prd=True), story(11, "ready", "afk", parent=10),
                   story(12, "ready", "afk", prio=0, depends=[10])]
        self.assertEqual(plan(*backlog).order, [11, 12])

    def test_a_bench_run_not_due_is_left_until_nothing_else_is_eligible(self):
        got = plan(story(1, "awaiting-bench", "hil", bench=True), story(2, "ready", "afk"),
                   bench=True, not_due={1})
        self.assertEqual(got.order, [2, 1])

    def test_a_halted_loop_shows_the_order_after_the_halt(self):
        backlog = [story(1, "blocked", "afk", needs_human=True), story(2, "ready", "afk")]
        self.assertEqual((plan(*backlog).halted_by, plan(*backlog).order), ([1], [2]))
        self.assertIn("halted by #1", draw(*backlog))


class Unlocks(unittest.TestCase):
    def test_counts_everything_downstream_of_what_a_human_owes(self):
        got = plan(story(1, blocker=True), story(2, "ready", "afk", depends=[1]),
                   story(3, "ready", "afk", depends=[2]), story(4, None, "afk"))
        self.assertEqual(got.unlocks, {1: [2, 3], 4: [4]})

    def test_a_dependency_into_another_feature_is_named(self):
        got = plan(story(10, "ready", prd=True), story(11, "ready", "afk", parent=10),
                   story(20, "ready", "afk", depends=[11]))
        self.assertIn("depend on PRD #10", got.reasons[20])

    def test_a_cycle_is_named_and_still_drawn(self):
        text = draw(story(1, "ready", "afk", depends=[2]), story(2, "ready", "afk", depends=[1]),
                    story(3, "ready", "afk", depends=[2]), story(4, "ready", "afk", depends=[4]))
        self.assertIn("Dependency cycle, so never picked: #1, #2, #4", text)
        for number in "1234":
            self.assertEqual(text.count("─ #%s S%s" % (number, number)), 1, text)


class Drawing(unittest.TestCase):
    def test_a_story_hangs_under_the_dependency_met_last(self):
        text = draw(story(1, "ready", "afk"), story(2, "ready", "afk"),
                    story(3, "ready", "afk", depends=[1, 2]), story(4, "in-review", "afk"),
                    story(5), claims={4: "here:2", 9: "far:1"})
        self.assertEqual(text.splitlines()[:5], [
            "      Orphan Stories",
            " run  ├─ #4 S4  [afk p1 in-review]  [Slot 2 is on it]",
            "   1  ├─ #1 S1  [afk p1]",
            "   2  └─ #2 S2  [afk p1]",
            "   3     └─ #3 S3  [afk p1]  [also after #1]"])
        self.assertIn("1 other open issue without Ralph labels.", text)

    def test_what_a_prd_puts_on_its_stories_is_said_once(self):
        text = draw(story(1, "ready", "afk"), story(10, "ready", prd=True, depends=[1]),
                    story(11, "ready", "afk", parent=10))
        self.assertEqual(text.count("after #1]"), 1, text)

    def test_a_title_cannot_reach_the_terminal_as_an_escape(self):
        hostile = dict(story(1, "ready", "afk"), title="a\033[2Jb\nc")
        self.assertNotIn("\033", draw(hostile))
        self.assertIn("#1 a [2Jb c", draw(hostile))


class Cli(unittest.TestCase):
    def run_cli(self, *args, cwd=None, env=None):
        return subprocess.run([RALPH, "--dry-run"] + list(args), cwd=cwd, env=env,
                              text=True, capture_output=True, timeout=30)

    def test_the_action_stays_the_first_line(self):
        got = self.run_cli(os.path.join(BACKLOGS, "ready.json"), "--graph")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertEqual(got.stdout.splitlines()[0], "start #10")
        self.assertIn("   1  ", got.stdout)

    def test_unreadable_claims_warn_and_still_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            gh = os.path.join(tmp, "gh")
            with open(gh, "w") as fh:
                fh.write("#!/bin/sh\ncat <<'END'\n%s\nEND\n"
                         % json.dumps([story(1, "ready", "afk")]))
            os.chmod(gh, 0o755)
            env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"],
                       GIT_CEILING_DIRECTORIES=os.path.dirname(tmp))
            got = self.run_cli(cwd=tmp, env=env)
        self.assertEqual((got.returncode, got.stdout), (0, "start #1\n"), got.stderr)
        self.assertIn("cannot read the Claims", got.stderr)


if __name__ == "__main__":
    unittest.main()
