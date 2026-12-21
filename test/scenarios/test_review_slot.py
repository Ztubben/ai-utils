"""Review fixes must advance the PR branch from a detached Slot (#176)."""
import json
import os
import subprocess
import unittest

import harness
import invariants
import ralph_review


class ReviewSlot(unittest.TestCase):
    def git(self, world, *args, cwd=None):
        return harness._git(list(args), cwd or world.slot_checkout('1'), world.env)

    def seed(self, arbitration=False):
        spec = harness.load('afk_happy_path')
        spec.pop('matrix', None)
        spec['agents'].update(review='strict' if arbitration else 'strict-once',
                              response='dispute-all' if arbitration else 'session-limit')
        if arbitration:
            # Deadlock must be reached before the human can request changes.
            spec['config']['review']['wait_minutes'] = 0.5
        world = harness.World(spec)
        self.addCleanup(world.cleanup)
        world.watch = invariants.Watch(world)
        proc = world.tick()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(world.watch.check(), [])
        state = world.state()
        pr, = state['pulls'].values()
        self.branch = pr['headRefName']
        self.reviewed = self.git(world, 'rev-parse', 'refs/heads/' + self.branch,
                                 cwd=world.remote)
        if arbitration:
            self.assertIn('state:blocked', state['issues']['1']['labels'])
            pr['comments'].append(dict(id=9001, node_id='IC_9001', author='maintainer',
                url='https://github.com/acme/target/pull/2#issuecomment-9001',
                body='/request-changes\nPlease append the fix.',
                createdAt='2026-12-01T00:00:00Z'))
            with open(world.state_path, 'w') as fh:
                json.dump(state, fh)
        # Reproduce the incident: local branch stale, remote reviewed head,
        # Slot detached. sync_slot also detaches before the next Tick's work.
        self.git(world, 'checkout', '-q', '--detach')
        self.git(world, 'branch', '-f', self.branch, self.reviewed + '^')
        return world

    def step(self, world, phase, profile='slot-fix'):
        proc = world.step(dict(slot='1', action='tick', agents={phase: profile}))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        harness.check_calls(world, 1, proc.stdout)
        self.assertEqual(world.watch.check(), [])
        return proc

    def assert_published(self, world, phase):
        calls = [c for c in world.calls() if c.get('phase') == phase]
        self.assertEqual(len([c for c in calls if c['profile'] == 'slot-fix']), 1)
        if phase == 'response':
            self.assertEqual(world.state()['issues']['1']['state'], 'CLOSED')
        else:
            self.assertEqual(len(ralph_review.arbitrations(
                world.state()['issues']['1']['comments'])), 1)
        ref = 'refs/heads/' + self.branch
        updates = [u for c in world.calls() if c['tool'] == 'git'
                   for u in c.get('refs', []) if u[2] == ref]
        self.assertTrue(any(old == self.reviewed and new != old
                            for old, new, _ in updates), updates)

    def test_detached_response_publishes_appended_fix(self):
        world = self.seed()
        self.step(world, 'response')
        self.assert_published(world, 'response')

    def test_detached_arbitration_publishes_appended_fix(self):
        world = self.seed(arbitration=True)
        self.step(world, 'arbitration')
        self.assert_published(world, 'arbitration')

    def test_refused_arbitration_retries_next_tick(self):
        world = self.seed(arbitration=True)
        proc = self.step(world, 'arbitration', 'slot-rewrite')
        self.assertIn('not a descendant', proc.stdout)
        self.assertIn('state:blocked', world.state()['issues']['1']['labels'])
        self.assertEqual(ralph_review.arbitrations(
            world.state()['issues']['1']['comments']), [])
        self.step(world, 'arbitration')
        self.assert_published(world, 'arbitration')

    def test_failed_arbitration_retries_next_tick(self):
        world = self.seed(arbitration=True)
        self.step(world, 'arbitration', 'session-limit')
        self.assertIn('state:blocked', world.state()['issues']['1']['labels'])
        self.step(world, 'arbitration')
        self.assert_published(world, 'arbitration')

    def test_checkout_failure_launches_no_agent_or_attempt(self):
        for arbitration in (False, True):
            with self.subTest(arbitration=arbitration):
                world = self.seed(arbitration)
                other = os.path.join(world.root, 'branch-holder')
                self.git(world, 'worktree', 'add', '-q', other, self.branch)
                before = len(world.calls())
                comments = world.state()['issues']['1']['comments']
                phase = 'arbitration' if arbitration else 'response'
                story_path = os.path.join(world.root, 'story.json')
                with open(story_path, 'w') as fh:
                    json.dump(world.state()['issues']['1'], fh)
                proc = subprocess.run([world.ralph, '--arbitrate-review' if arbitration
                                       else '--respond-review', story_path, '.ralph.yml'],
                    cwd=world.slot_checkout('1'), env=world.env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertIn('could not check out', proc.stdout)
                self.assertEqual([c for c in world.calls()[before:]
                                  if c.get('phase') == phase], [])
                self.assertEqual(world.state()['issues']['1']['comments'], comments)
