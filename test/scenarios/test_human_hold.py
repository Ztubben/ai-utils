"""A Story held for a human approval keeps no Slot waiting (#195)."""
import json
import unittest

import harness
import invariants
import ralph_review

BODY = "## Acceptance Criteria\n- [ ] it exists\n\nParent: None\nDepends on: None\n"


class HumanHold(unittest.TestCase):
    def world(self):
        spec = harness.load('afk_happy_path')
        spec.pop('matrix', None)
        spec['config']['control_plane'] = {'protected': ['story-1.txt']}
        # HIL, so it parks at awaiting-bench without moving main: the fake
        # refuses to merge the held Story's head once it is behind its base.
        spec['github']['issues'].append(
            dict(number=2, title='Unrelated work', body=BODY,
                 labels=['type:hil', 'prio:2', 'state:ready']))
        world = harness.World(spec)
        self.addCleanup(world.cleanup)
        world.watch = invariants.Watch(world)
        world.watch.check()
        return world

    def tick(self, world, final=False):
        proc = world.tick()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        harness.check_calls(world, 1, proc.stdout)
        self.assertEqual(world.watch.check(final=final), [])
        return proc.stdout

    def held_pull(self, world):
        return next(p for p in world.state()['pulls'].values()
                    if p['headRefName'].startswith('ralph/1-'))

    def assert_held(self, world, output):
        """Still In Review, one notice, no Handoff, no Claim, no window."""
        issue = world.state()['issues']['1']
        self.assertIn('state:in-review', issue['labels'])
        bodies = [c['body'] for c in issue['comments']]
        self.assertEqual(len([b for b in bodies
                              if 'ralph-control-plane-hold:v1' in b]), 1)
        self.assertEqual([b for b in bodies if 'ralph:handoff' in b], [])
        self.assertNotIn('review window closed', output)
        self.assertEqual(harness._git(
            ['--git-dir', world.remote, 'for-each-ref', 'refs/ralph/claims'],
            world.checkout, world.env), '')

    def test_a_held_story_frees_the_slot_until_the_human_approves(self):
        world = self.world()

        output = self.tick(world)
        self.assert_held(world, output)
        self.assertIn('state:awaiting-bench', world.state()['issues']['2']['labels'])

        launched = len([c for c in world.calls() if c.get('phase')])
        output = self.tick(world)
        self.assert_held(world, output)
        self.assertEqual(len([c for c in world.calls() if c.get('phase')]), launched)

        state = world.state()
        pull = self.held_pull(world)
        head = harness._git(['--git-dir', world.remote, 'rev-parse',
                             'refs/heads/' + pull['headRefName']],
                            world.checkout, world.env)
        state['pulls'][str(pull['number'])]['reviews'].append(dict(
            id=9001, node_id='PRR_9001', author='maintainer', body='',
            state='APPROVED', submittedAt='2026-12-01T00:00:00Z', commit_id=head))
        with open(world.state_path, 'w') as fh:
            json.dump(state, fh)

        self.tick(world, final=True)
        issue = world.state()['issues']['1']
        self.assertEqual(issue['state'], 'CLOSED')
        self.assertEqual(len(ralph_review.arbitrations(issue['comments'])), 1)


if __name__ == '__main__':
    unittest.main()
