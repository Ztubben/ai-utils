"""A red check on an In Review head is repaired, not waited out (#228)."""
import json
import unittest

import harness
import invariants
import ralph_review

BODY = "## Acceptance Criteria\n- [ ] it exists\n\nParent: None\nDepends on: None\n"
LINK = "https://github.com/acme/target/actions/runs/7001/job/8001"


class RedCi(unittest.TestCase):
    def world(self, agents=None, second_story=False, slots=None, **github):
        spec = harness.load('red_ci_is_repaired')
        spec['github'].update(github)
        spec['agents'].update(agents or {})
        if slots:
            spec['slots'] = slots
            spec['config']['concurrency'] = {'max_slots': len(slots)}
        if second_story:
            # HIL, so it ends its Tick at awaiting-bench and leaves main alone.
            spec['github']['issues'].append(
                dict(number=2, title='Unrelated work', body=BODY,
                     labels=['type:hil', 'prio:2', 'state:ready']))
        world = harness.World(spec)
        self.addCleanup(world.cleanup)
        world.watch = invariants.Watch(world)
        world.watch.check()
        return world

    def tick(self, world, final=False, slot='1'):
        proc = world.tick(slot=slot)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        harness.check_calls(world, 1, proc.stdout)
        self.assertEqual(world.watch.check(final=final), [])
        self.assertNotIn('review window closed', proc.stdout)
        return proc.stdout

    def phases(self, world, story=1):
        return [c['phase'] for c in world.calls()
                if c.get('phase') and c.get('story') == story]

    def issue(self, world, number=1):
        return world.state()['issues'][str(number)]

    def bodies(self, world, marker):
        return [c['body'] for c in self.issue(world)['comments']
                if marker in c['body']]

    def claims(self, world):
        return harness._git(['--git-dir', world.remote, 'for-each-ref',
                             'refs/ralph/claims'], world.checkout, world.env)

    def test_the_repaired_head_gets_its_own_ci_and_review_and_merges(self):
        world = self.world()
        self.tick(world, final=True)
        self.assertEqual(self.phases(world),
                         ['iteration', 'review', 'repair', 'review'])
        reviews = [c for c in world.calls() if c.get('phase') == 'review']
        self.assertNotEqual(reviews[0]['head'], reviews[1]['head'])
        prompt = next(c['prompt'] for c in world.calls()
                      if c.get('phase') == 'repair')
        self.assertIn(LINK, prompt)
        self.assertIn('git 2.43 orders refs differently', prompt)
        self.assertEqual(len(self.bodies(world, 'ralph:attempt')), 1)
        self.assertEqual(self.issue(world)['state'], 'CLOSED')
        self.assertIn('| repair |', self.bodies(world, 'ralph-usage-ledger')[0])

    def test_a_check_that_is_red_before_any_review_is_repaired_first(self):
        world = self.world(ci_pending_reads=0)
        self.tick(world, final=True)
        self.assertEqual(self.phases(world), ['iteration', 'repair', 'review'])

    def test_a_requested_change_is_answered_before_the_red_check(self):
        world = self.world(agents={'review': 'strict-once'}, ci_red_heads=2)
        self.tick(world, final=True)
        phases = self.phases(world)
        self.assertEqual(phases[:3], ['iteration', 'review', 'response'])
        self.assertIn('repair', phases[3:])
        self.assertEqual(self.issue(world)['state'], 'CLOSED')

    def test_a_story_that_stays_red_is_blocked_at_its_attempts(self):
        world = self.world(ci_red_heads=99, ci_pending_reads=0)
        output = self.tick(world, final=True)
        self.assertEqual(self.phases(world), ['iteration'] + ['repair'] * 3)
        self.assertEqual(len(self.bodies(world, 'ralph:attempt')), 3)
        labels = self.issue(world)['labels']
        self.assertIn('state:blocked', labels)
        self.assertNotIn('needs-human', labels)
        self.assertEqual(ralph_review.rounds_spent(self.issue(world)['comments']), 0)
        self.assertIn('red CI', output)

    def test_a_repair_without_a_commit_parks_and_the_tick_works_on(self):
        world = self.world(agents={'repair': 'literal-noop'}, second_story=True,
                           slots=['1', '2'], ci_pending_reads=0)
        self.tick(world)
        self.assertIn('needs-human', self.issue(world)['labels'])
        self.assertIn('state:in-review', self.issue(world)['labels'])
        notice, = self.bodies(world, 'ralph:parked')
        self.assertIn('`test` (%s)' % LINK, notice)
        self.assertEqual(self.claims(world), '')
        self.assertIn('state:awaiting-bench', self.issue(world, 2)['labels'])

        # A human unparks it without fixing anything; another Slot picks it up.
        state = world.state()
        state['issues']['1']['labels'].remove('needs-human')
        with open(world.state_path, 'w') as fh:
            json.dump(state, fh)
        self.tick(world, slot='2')
        self.assertEqual(self.phases(world).count('repair'), 1)
        self.assertEqual(len(self.bodies(world, 'ralph:attempt')), 1)
        self.assertIn('needs-human', self.issue(world)['labels'])
        self.assertEqual(self.claims(world), '')


if __name__ == '__main__':
    unittest.main()
