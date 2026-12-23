"""A human decision on a deadlocked Story starts a fresh round budget (#227).

On #168 / PR #221 a human's Request changes was answered with a fix that no
Review Agent ever judged: the budget the deadlock had spent was still spent, so
the Story escalated again at once.
"""
import json
import unittest

import harness
import invariants
import ralph_review

MARKER, NATIVE = 'marker', 'native'


class ArbitrationBudget(unittest.TestCase):
    def deadlocked(self):
        spec = harness.load('afk_happy_path')
        spec.pop('matrix', None)
        spec['agents'] = {'implementation': 'cooperative', 'review': 'strict',
                          'response': 'dispute-all', 'arbitration': 'slot-fix'}
        self.world = harness.World(spec)
        self.addCleanup(self.world.cleanup)
        self.watch = invariants.Watch(self.world)
        self.watch.check()
        self.tick()
        self.assert_deadlocked(rounds=3)

    def tick(self, final=False, **agents):
        proc = self.world.step(dict(slot='1', action='tick', agents=agents))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        harness.check_calls(self.world, 1, proc.stdout)
        self.assertEqual(self.watch.check(final=final), [], proc.stdout)

    def story(self):
        return self.world.state()['issues']['1']

    def phases(self):
        return [c['phase'] for c in self.world.calls() if c.get('phase')]

    def notices(self):
        pr, = self.world.state()['pulls'].values()
        return [c['body'] for c in pr['comments'] if 'review deadlocked' in c['body']]

    def assert_deadlocked(self, rounds):
        self.assertIn('state:blocked', self.story()['labels'])
        self.assertEqual(ralph_review.rounds_spent(self.story()['comments']), rounds)

    def request_changes(self, how, ident):
        """The human decides, and the Tick has the Implementation Agent fix it."""
        state = self.world.state()
        pr, = state['pulls'].values()
        # Later than anything the Loop wrote, and than any earlier decision.
        when = '2099-01-01T00:00:%02dZ' % (ident % 60)
        if how == MARKER:
            pr['comments'].append(dict(
                id=ident, node_id='IC_%d' % ident, author='maintainer',
                url='https://github.com/acme/target/pull/2#issuecomment-%d' % ident,
                body='/request-changes\nPlease append the fix.', createdAt=when))
        else:
            head = harness._git(['--git-dir', self.world.remote, 'rev-parse',
                                 'refs/heads/' + pr['headRefName']],
                                self.world.checkout, self.world.env)
            pr['reviews'].append(dict(
                id=ident, node_id='PRR_%d' % ident, author='maintainer',
                body='Please append the fix.', state='CHANGES_REQUESTED',
                submittedAt=when, commit_id=head))
        with open(self.world.state_path, 'w') as fh:
            json.dump(state, fh)
        before = len(self.phases())
        self.tick()
        self.assertEqual(self.phases()[before:], ['arbitration'])
        self.assertIn('state:in-review', self.story()['labels'])

    def test_the_fix_is_reviewed_and_agreement_completes_the_story(self):
        for how in (MARKER, NATIVE):
            with self.subTest(how):
                self.deadlocked()
                self.request_changes(how, 9001)
                before = len(self.phases())
                self.tick(final=True, review='cooperative')
                self.assertEqual(self.phases()[before:], ['review'])
                self.assertEqual(self.story()['state'], 'CLOSED')
                self.assertEqual(len(self.notices()), 1)

    def test_every_arbitration_buys_one_full_budget(self):
        self.deadlocked()
        self.request_changes(MARKER, 9001)
        before = len(self.phases())
        self.tick()
        self.assertEqual(self.phases()[before:],
                         ['review', 'response', 'review', 'response', 'review'])
        self.assert_deadlocked(rounds=6)
        first, second = self.notices()
        self.assertIn('its 3 Negotiation Rounds ended', first)
        self.assertIn('its 3 Negotiation Rounds since the last human decision '
                      'ended', second)

        self.request_changes(NATIVE, 9002)
        self.tick(final=True, review='cooperative')
        self.assertEqual(self.story()['state'], 'CLOSED')
        self.assertEqual(len(ralph_review.arbitrations(self.story()['comments'])), 2)


if __name__ == '__main__':
    unittest.main()
