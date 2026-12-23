"""Feature integration must wait for GitHub, even after a green local gate (#171)."""
import json
import unittest

import test_reconciliation_claims
import harness
import invariants


class FeatureChecks(unittest.TestCase):
    world = test_reconciliation_claims.ReconciliationClaims.world

    def tick(self, world):
        if not hasattr(world, '_feature_watch'):
            world._feature_watch = invariants.Watch(world)
        proc = world.tick()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        harness.check_calls(world, 1, proc.stdout)
        self.assertEqual(world._feature_watch.check(), [])
        return proc

    def set_ci(self, world, verdict=None, review=True):
        state = world.state()
        state['ci'] = ([] if verdict is None else [dict(
            name='test', status='IN_PROGRESS' if verdict == 'PENDING' else 'COMPLETED', conclusion=verdict)])
        if review:
            state['ci'].append(dict(context='ralph/model-review', state='SUCCESS'))
        with open(world.state_path, 'w') as fh:
            json.dump(state, fh)

    def test_failed_ci_blocks_feature_despite_green_local_gate(self):
        world = self.world(feature=True)
        self.set_ci(world, 'FAILURE')
        proc = self.tick(world)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        state = world.state()
        pr, = self.feature_prs(state)
        self.assertEqual(pr['state'], 'OPEN')
        prd = state['issues']['10']
        self.assertIn('ready-for-human', prd['labels'])
        self.assertNotIn('needs-human', prd['labels'])
        self.assertIn('test', prd['comments'][-1]['body'])
        self.assertIn(pr['url'], prd['comments'][-1]['body'])

    def test_pending_then_failed_review_blocks_existing_pr(self):
        world = self.world(feature=True)
        self.set_ci(world, None, review=False)
        self.tick(world)
        state = world.state()
        pr, = self.feature_prs(state)
        number = pr['number']
        state['ci'] = [dict(name='test', status='COMPLETED', conclusion='SUCCESS'),
                       dict(context='ralph/model-review', state='FAILURE')]
        with open(world.state_path, 'w') as fh:
            json.dump(state, fh)
        self.tick(world)
        state = world.state()
        pr, = self.feature_prs(state)
        self.assertEqual(pr['number'], number)
        self.assertEqual(pr['state'], 'OPEN')
        self.assertIn('ready-for-human', state['issues']['10']['labels'])
        self.assertIn('ralph/model-review', state['issues']['10']['comments'][-1]['body'])

    def test_missing_checks_wait_then_reuse_pr(self):
        for verdict, review in [(None, True), ('PENDING', True), ('PENDING', False)]:
            with self.subTest(verdict=verdict, review=review):
                world = self.world(feature=True)
                self.set_ci(world, verdict, review)
                self.tick(world)
                pr, = self.feature_prs(world.state())
                self.assertEqual(pr['state'], 'OPEN')
                self.assertNotIn('ready-for-human', world.state()['issues']['10']['labels'])
                self.set_ci(world, 'SUCCESS', review)
                proc = self.tick(world)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                pr, = self.feature_prs(world.state())
                self.assertEqual(pr['state'], 'MERGED')
                merges = [c['argv'] for c in world.calls() if c['tool'] == 'gh'
                          and c['argv'][:2] == ['pr', 'merge']]
                self.assertEqual(len(merges), 1)
                self.assertIn('--match-head-commit', merges[0])
                self.assertNotIn('--admin', merges[0])
                # The inherited review is written once, on the head that merged.
                writes = [c['argv'] for c in world.calls() if c['tool'] == 'gh'
                          and c['argv'][:1] == ['api'] and 'statuses/' in ' '.join(c['argv'])]
                self.assertEqual(len(writes), 0 if review else 1)
                if writes:
                    self.assertIn('repos/{owner}/{repo}/statuses/' + pr['mergedHeadOid'], writes[0])

    def test_the_feature_heads_gating_governs_the_pass_not_the_bases(self):
        """#190: the base's only step is red; the head replaced it with two."""
        world = self.world(feature=True, blocker=True, head_gating=[
            dict(name='install', run='true'), dict(name='check', run='true')])
        self.set_ci(world, 'SUCCESS')  # only the base's `test` has reported
        self.tick(world)
        state = world.state()
        self.assertNotIn('ready-for-human', state['issues']['10']['labels'])
        pr, = self.feature_prs(state)
        self.assertEqual(pr['state'], 'OPEN')  # the head's checks are required
        state['ci'] = [dict(name=name, status='COMPLETED', conclusion='SUCCESS')
                       for name in ('install', 'check')]
        with open(world.state_path, 'w') as fh:
            json.dump(state, fh)
        self.tick(world)
        pr, = self.feature_prs(world.state())
        self.assertEqual(pr['state'], 'MERGED')

    def test_a_deferred_step_is_left_to_the_check_on_the_feature_head(self):
        """#216: its command is red, so running it locally would block."""
        world = self.world(feature=True, blocker=True, head_gating=[
            dict(name='test', run='false', runs='github')])
        self.set_ci(world, 'PENDING')
        self.tick(world)
        state = world.state()
        self.assertNotIn('ready-for-human', state['issues']['10']['labels'])
        pr, = self.feature_prs(state)
        self.assertEqual(pr['state'], 'OPEN')
        self.set_ci(world, 'SUCCESS')
        self.tick(world)
        pr, = self.feature_prs(world.state())
        self.assertEqual(pr['state'], 'MERGED')

    @staticmethod
    def feature_prs(state):
        return [p for p in state['pulls'].values() if p['headRefName'].startswith('feature/')]
