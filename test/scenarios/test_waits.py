"""Harness barriers fail with a useful deadline instead of hanging (#180)."""
import os
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import harness

sys.path.insert(0, harness.FAKES)
import support


class BoundedWaits(unittest.TestCase):
    def test_stuck_wait_expires_on_monotonic_deadline_without_real_sleep(self):
        with mock.patch.object(support.time, 'monotonic', side_effect=[10, 10, 11]), \
             mock.patch.object(support.time, 'sleep') as sleep:
            with self.assertRaisesRegex(TimeoutError, 'missing barrier'):
                support.wait_until(lambda: False, 'missing barrier', timeout=1)
        sleep.assert_called_once_with(0.01)

    def test_satisfied_wait_returns_without_sleep(self):
        with mock.patch.object(support.time, 'sleep') as sleep:
            support.wait_until(lambda: True, 'already ready', timeout=0)
        sleep.assert_not_called()

    def test_both_fake_barriers_have_a_deadline_naming_the_resume_file(self):
        with tempfile.TemporaryDirectory() as root:
            for fake in ('gh', 'agent'):
                with self.subTest(fake=fake):
                    gate = os.path.join(root, fake)
                    module = runpy.run_path(os.path.join(harness.FAKES, fake))
                    env = dict(os.environ, SCENARIO_PAUSE=gate,
                               SCENARIO_PAUSE_ISSUE='1', SCENARIO_WAIT_TIMEOUT='0')
                    with mock.patch.dict(os.environ, env, clear=True), \
                         mock.patch.object(sys, 'stdin') as stdin, \
                         mock.patch.object(support.time, 'sleep', side_effect=AssertionError('unbounded barrier')):
                        stdin.read.return_value = '# Ralph Iteration Prompt (v1)\nNext action: start #1.'
                        with self.assertRaisesRegex(TimeoutError, gate + '.resume'):
                            module['main'](['issue', 'view', '1'] if fake == 'gh' else [])

    def test_the_scripted_agent_does_no_work_outside_a_scenario_world(self):
        # A barrier that did not hold once let it push to the real origin (#188).
        env = {k: v for k, v in os.environ.items() if not k.startswith('SCENARIO_')}
        with tempfile.TemporaryDirectory() as empty:
            proc = subprocess.run(
                [sys.executable, os.path.join(harness.FAKES, 'agent')], cwd=empty, env=env,
                input='# Ralph Iteration Prompt (v1)\nNext action: start #1.',
                capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertIn('not a scenario world', proc.stderr)

    def test_tick_pause_timeout_names_requested_pause_and_slot(self):
        world = harness.World(harness.load('two_slots_different_stories'))
        self.addCleanup(world.cleanup)
        # No fake will create the barrier: simulate a live but stuck Tick.
        proc = mock.Mock()
        proc.poll.return_value = None
        try:
            with mock.patch.object(harness.subprocess, 'Popen', return_value=proc):
                with self.assertRaisesRegex(harness.ScenarioFailure, 'Slot 1.*issue-view'):
                    world.step({'slot': '1', 'action': 'tick', 'pause': 'issue-view',
                                'issue': 1}, timeout=0)
        finally:
            # This mock owns no process group; remove it before World cleanup.
            if '1' in world.active:
                _, output = world.active.pop('1')
                output.close()
