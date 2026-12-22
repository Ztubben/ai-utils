"""An In Review Story is brought up to date with its base just before it
completes (#168, ADR-0011)."""
import json
import os
import unittest

import harness
import invariants
import ralph_failure
import ralph_review

FEATURE = 'feature/10-greeting-feature'
SHARED = ['line %d' % n for n in range(1, 13)]


def shared(**changed):
    """shared.txt with some of its lines changed: `shared(l8='x')`."""
    lines = list(SHARED)
    for key, text in changed.items():
        lines[int(key[1:]) - 1] = text
    return '\n'.join(lines) + '\n'


class BaseUpdate:
    """Every case, for the base an Orphan and a Feature Story each has."""

    feature = False

    def world(self, moves=(), protected=(), profile='cooperative'):
        spec = harness.load('afk_happy_path')
        spec.pop('matrix', None)
        # One round only: a Story approved in its last round must still get the
        # new one a changed patch owes it.
        spec['config']['review']['max_rounds'] = 1
        if protected:
            spec['config']['control_plane'] = {'protected': list(protected)}
        spec['agents']['implementation'] = 'cooperative'
        spec['agents']['iteration'] = profile
        spec['github'].update(ci_pending_reads=2, base_moves=list(moves))
        if self.feature:
            story = spec['github']['issues'][0]
            story['body'] = story['body'].replace('Parent: None', 'Parent: #10')
            spec['github']['issues'].append(dict(
                number=10, title='Greeting feature', labels=['prd'],
                body='## Problem\nNo greeting.\n\nDepends on: None\n'))
        world = harness.World(spec)
        self.addCleanup(world.cleanup)
        with open(os.path.join(world.checkout, 'shared.txt'), 'w') as fh:
            fh.write(shared())
        self.git(world, 'add', 'shared.txt')
        self.git(world, 'commit', '-q', '-m', 'a file worth sharing')
        self.git(world, 'push', '-q', 'origin', 'main')
        world.watch = invariants.Watch(world)
        world.watch.check()
        return world

    def git(self, world, *args):
        return harness._git(list(args), world.checkout, world.env)

    def remote(self, world, *args):
        return self.git(world, '--git-dir', world.remote, *args)

    def tick(self, world):
        proc = world.tick()
        self.assertEqual(proc.returncode, 0, proc.stdout)
        harness.check_calls(world, 1, proc.stdout)
        self.assertEqual(world.watch.check(), [], proc.stdout)
        return proc.stdout

    def pull(self, world):
        pr, = world.state()['pulls'].values()
        return pr

    def story(self, world):
        return world.state()['issues']['1']

    def bodies(self, world):
        return [c['body'] for c in self.story(world)['comments']]

    def reviewed(self, world):
        """The heads the Review Agent was launched on, in order."""
        return [c['head'] for c in world.calls() if c.get('phase') == 'review']

    def assert_merged_up_to_date(self, world, output):
        pr = self.pull(world)
        self.assertEqual((self.story(world)['state'], pr['state']),
                         ('CLOSED', 'MERGED'), output)
        self.assertEqual(pr['baseRefName'], FEATURE if self.feature else 'main')
        self.remote(world, 'merge-base', '--is-ancestor', pr['mergedBaseOid'],
                    pr['mergedHeadOid'])
        for head in self.reviewed(world):
            self.remote(world, 'merge-base', '--is-ancestor', head,
                        pr['mergedHeadOid'])
        return pr

    def merges(self, world, pr):
        return self.remote(world, 'rev-list', '--merges', '--first-parent',
                           '%s..%s' % (pr['mergedBaseOid'], pr['mergedHeadOid'])).split()

    def approve(self, world, ident):
        state = world.state()
        pr, = state['pulls'].values()
        head = self.remote(world, 'rev-parse', 'refs/heads/' + pr['headRefName'])
        pr['reviews'].append(dict(
            id=ident, node_id='PRR_%d' % ident, author='maintainer', body='',
            state='APPROVED', submittedAt='2026-12-01T00:00:%02dZ' % (ident % 60),
            commit_id=head))
        with open(world.state_path, 'w') as fh:
            json.dump(state, fh)
        return head

    def move_base(self, world, **files):
        base = FEATURE if self.feature else 'main'
        clone = os.path.join(world.root, 'sibling')
        harness._git(['clone', '-q', '-b', base, world.remote, clone], world.root, world.env)
        for name, text in files.items():
            with open(os.path.join(clone, name + '.txt'), 'w') as fh:
                fh.write(text)
        harness._git(['add', '-A'], clone, world.env)
        harness._git(['commit', '-q', '-m', 'a sibling landed'], clone, world.env)
        harness._git(['push', '-q', 'origin', base], clone, world.env)

    def test_an_up_to_date_story_completes_as_before(self):
        world = self.world()
        pr = self.assert_merged_up_to_date(world, self.tick(world))
        self.assertEqual(self.merges(world, pr), [])
        self.assertEqual(self.reviewed(world), [pr['mergedHeadOid']])
        self.assertEqual([b for b in self.bodies(world) if 'ralph-base-update' in b], [])

    def test_an_identical_change_carries_its_review_over_a_base_that_moves_twice(self):
        world = self.world([{'other.txt': 'one\n'}, {'other.txt': 'two\n'}])
        pr = self.assert_merged_up_to_date(world, self.tick(world))
        self.assertEqual(world.state()['base_moves'], [])
        self.assertEqual(len(self.merges(world, pr)), 2)
        reviewed, = self.reviewed(world)
        self.assertNotEqual(reviewed, pr['mergedHeadOid'])
        record = ralph_review.base_update(self.story(world)['comments'], pr['mergedHeadOid'])
        self.assertEqual(record['review'], reviewed)

    def test_a_human_approval_carries_with_an_identical_change(self):
        world = self.world(protected=['story-1.txt'])
        self.tick(world)
        self.move_base(world, other='one\n')
        approved = self.approve(world, 9001)
        # As on a machine that never worked this Story: no local branch.
        branch = self.pull(world)['headRefName']
        self.git(world, 'branch', '-D', branch)
        pr = self.assert_merged_up_to_date(world, self.tick(world))
        self.assertEqual(self.git(world, 'rev-parse', 'refs/heads/' + branch).strip(),
                         pr['mergedHeadOid'])
        self.assertEqual(self.reviewed(world), [approved])
        record = ralph_review.base_update(self.story(world)['comments'], pr['mergedHeadOid'])
        self.assertEqual((record['review'], record['approval']), (approved, approved))

    def test_a_changed_patch_gets_a_new_review_round(self):
        world = self.world([{'shared.txt': shared(l8='line 8, changed on the base')}],
                           profile='edit-shared')
        pr = self.assert_merged_up_to_date(world, self.tick(world))
        first, second = self.reviewed(world)
        self.assertNotEqual(first, second)
        self.assertEqual(second, pr['mergedHeadOid'])
        record = ralph_review.base_update(self.story(world)['comments'], second)
        self.assertIsNone(record['review'])

    def test_only_a_changed_protected_patch_asks_for_approval_again(self):
        for path, asked in (('story-1.txt', 1), ('shared.txt', 2)):
            with self.subTest(protected=path):
                world = self.world(protected=[path], profile='edit-shared')
                self.tick(world)
                self.move_base(world, shared=shared(l8='line 8, changed on the base'))
                self.approve(world, 9001)
                output = self.tick(world)
                if asked == 2:
                    self.assertEqual(self.pull(world)['state'], 'OPEN')
                    self.approve(world, 9002)
                    output = self.tick(world)
                self.assert_merged_up_to_date(world, output)
                self.assertEqual(len(self.reviewed(world)), 2)
                self.assertEqual(len([b for b in self.bodies(world)
                                      if 'ralph-control-plane-hold:v1' in b]), asked)

    def assert_parked(self, world, head, output):
        pr, story = self.pull(world), self.story(world)
        self.assertEqual(pr['state'], 'OPEN')
        self.assertEqual(self.remote(world, 'rev-parse', 'refs/heads/' + pr['headRefName']), head)
        self.assertIn('needs-human', story['labels'], output)
        self.assertIn('state:in-review', story['labels'])
        parked, = [b for b in self.bodies(world) if ralph_failure.PARKED_MARKER in b]
        self.assertIn('story-1.txt', parked)
        self.assertIn(FEATURE if self.feature else 'main', parked)
        self.assertEqual(ralph_failure.count_attempts(story['comments']), 0)
        self.assertNotIn('--check-breaker', output)
        slot = world.slot_env('1')['RALPH_SLOT_DIR']
        for tree in filter(os.path.isdir, (world.checkout, slot)):
            self.assertEqual(harness._git(['status', '--porcelain', '-uno'], tree, world.env), '')

    def test_a_conflict_that_starts_no_ci_parks_the_story(self):
        world = self.world()
        # The conflict lands before the first poll, so CI never starts.
        state = world.state()
        state['conflict_on_create'] = {'story-1.txt': 'the base got there first\n'}
        with open(world.state_path, 'w') as fh:
            json.dump(state, fh)
        output = self.tick(world)
        head = self.remote(world, 'rev-parse', 'refs/heads/' + self.pull(world)['headRefName'])
        self.assert_parked(world, head, output)
        self.assertEqual(world.state().get('ci_heads', []), [])
        self.assertEqual(self.reviewed(world), [])
        # Parked once, not once per Tick.
        self.assert_parked(world, head, self.tick(world))

    def test_a_base_that_conflicts_while_ci_runs_parks_the_story(self):
        world = self.world([{'other.txt': 'one\n'},
                            {'story-1.txt': 'the base got there first\n'}])
        output = self.tick(world)
        head = self.remote(world, 'rev-parse', 'refs/heads/' + self.pull(world)['headRefName'])
        # The first update landed; the second conflicted and moved nothing.
        self.assertIsNotNone(ralph_review.base_update(self.story(world)['comments'], head))
        self.assert_parked(world, head, output)


class OrphanStory(BaseUpdate, unittest.TestCase):
    pass


class FeatureStory(BaseUpdate, unittest.TestCase):
    feature = True


if __name__ == '__main__':
    unittest.main()
