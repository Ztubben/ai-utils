"""The green gate means the whole suite ran (#86, PRD #85).

`test/run.sh` used to skip the bats orchestration tier when bats was absent, so
a local "green" -- and the Loop's own gating when it works on ai-utils -- could
mean half the suite ran. These tests pin the refusal and the tier report.
"""
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import textwrap
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
RUNNER = os.path.join(REPO_ROOT, "test", "run.sh")
README = os.path.join(REPO_ROOT, "README.md")


class GateRefusesAPartialSuite(unittest.TestCase):
    def test_missing_bats_fails_loudly_before_any_tier_runs(self):
        # A PATH holding only what the runner needs to reach its prerequisite
        # check -- deliberately no bats. python3 is included so that, were the
        # check missing, the unit tier would start and the test would notice.
        with tempfile.TemporaryDirectory() as bindir:
            for tool in ("bash", "dirname", "python3"):
                os.symlink(shutil.which(tool), os.path.join(bindir, tool))
            proc = subprocess.run(
                [shutil.which("bash"), RUNNER],
                env={"PATH": bindir},
                capture_output=True,
                text=True,
                timeout=60,
            )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("bats is not installed", proc.stderr)
        self.assertNotIn("== unit tests ==", proc.stdout)


class GateRunsEveryTier(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.test_dir = self.root / "test"
        for name in ("unit", "bats", "scenarios", "tools"):
            (self.test_dir / name).mkdir(parents=True)
        for file in ("run.sh", "run_parallel.py"):
            shutil.copyfile(Path(RUNNER).with_name(file), self.test_dir / file)
        (self.test_dir / "bats" / "sample.bats").touch()
        self.bats = self.test_dir / "tools" / "bats"

    def write_tier(self, tier, body):
        (self.test_dir / tier / "test_sample.py").write_text(textwrap.dedent(body))

    def fake_bats(self, body):
        self.bats.write_text("#!/usr/bin/env python3\n" + textwrap.dedent(body))
        self.bats.chmod(0o755)

    def write_passing_tiers(self):
        for tier in ("unit", "scenarios"):
            self.write_tier(tier, """
                import unittest
                class Example(unittest.TestCase):
                    def test_passes(self):
                        pass
            """)
        self.fake_bats("pass")

    def gate_env(self, jobs):
        return dict(os.environ, RALPH_TEST_JOBS=str(jobs),
                    PATH=str(self.bats.parent) + os.pathsep + os.environ["PATH"])

    def run_gate(self, jobs):
        return subprocess.run(
            [shutil.which("bash"), str(self.test_dir / "run.sh")],
            cwd=self.root, env=self.gate_env(jobs), text=True, capture_output=True,
            timeout=30,
        )

    def test_runner_names_every_tier_in_both_modes(self):
        self.write_passing_tiers()
        for jobs in (1, 4):
            with self.subTest(jobs=jobs):
                proc = self.run_gate(jobs)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertTrue(proc.stdout.rstrip().endswith("== tiers run: unit bats scenarios =="))

    def test_failures_from_every_tier_are_reported(self):
        for tier in ("unit", "scenarios"):
            self.write_tier(tier, f"""
                import unittest
                class Example(unittest.TestCase):
                    def test_fails(self):
                        self.fail("{tier} failure sentinel")
            """)
        self.fake_bats("""
            import sys
            sys.exit("bats failure sentinel")
        """)
        proc = self.run_gate(4)
        self.assertNotEqual(proc.returncode, 0)
        for tier in ("unit", "bats", "scenarios"):
            self.assertIn(f"{tier} failure sentinel", proc.stderr)

    def test_parallel_jobs_overlap_and_have_distinct_temp_directories(self):
        # Each job needs the other tiers to begin before it can finish. Creating
        # the same filename exclusively also catches a shared temp directory.
        callback = """
            import os
            from pathlib import Path
            import time
            name = TIER_NAME
            with (Path(os.environ["TMPDIR"]) / "fixed-resource").open("x"):
                pass
            Path(name).touch()
            deadline = time.monotonic() + 10
            while not all(Path(tier).exists() for tier in ("unit", "bats", "scenarios")):
                if time.monotonic() >= deadline:
                    raise RuntimeError("The tiers did not overlap")
                time.sleep(0.02)
        """
        for tier in ("unit", "scenarios"):
            body = textwrap.indent(textwrap.dedent(callback).replace("TIER_NAME", repr(tier)),
                                   "        ")
            preamble = (
                "import unittest\n"
                "class Example(unittest.TestCase):\n"
                "    def test_can_run_alongside_other_tiers(self):\n"
            )
            self.write_tier(tier, preamble + body)
        self.fake_bats(callback.replace("TIER_NAME", repr("bats")))
        proc = self.run_gate(3)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_a_tier_without_tests_is_a_failure(self):
        for tier in ("unit", "scenarios"):
            with self.subTest(tier=tier):
                self.write_passing_tiers()
                (self.test_dir / tier / "test_sample.py").unlink()
                proc = self.run_gate(4)
                self.assertNotEqual(proc.returncode, 0, proc.stdout)
                self.assertIn(f"no tests found in {tier}", proc.stderr)

    def test_output_during_discovery_does_not_break_the_gate(self):
        self.write_passing_tiers()
        self.write_tier("unit", """
            import sys
            import unittest
            print("stdout noise")
            print("stderr noise", file=sys.stderr)
            class Example(unittest.TestCase):
                def test_passes(self):
                    pass
        """)
        proc = self.run_gate(4)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("== tiers run: unit bats scenarios ==", proc.stdout)

    def test_an_unremovable_temp_directory_does_not_abort_the_gate(self):
        self.write_passing_tiers()
        # A leftover process that keeps writing makes the removal fail with
        # "Directory not empty"; fail it the same way without the race.
        self.write_tier("unit", """
            import os
            import unittest
            class Example(unittest.TestCase):
                def test_leaves_a_busy_directory(self):
                    os.mkdir(os.path.join(os.environ["TMPDIR"], "busy"))
        """)
        (self.test_dir / "tools" / "sitecustomize.py").write_text(textwrap.dedent("""
            import os
            real = os.rmdir
            def rmdir(path, *args, **kwargs):
                if os.path.basename(os.fspath(path)) == "busy":
                    raise OSError(39, "Directory not empty", path)
                return real(path, *args, **kwargs)
            os.rmdir = rmdir
        """))
        self.fake_bats("""
            import sys
            sys.exit("bats failure sentinel")
        """)
        env = dict(self.gate_env(2),
                   PYTHONPATH=str(self.test_dir / "tools"))
        proc = subprocess.run([shutil.which("bash"), str(self.test_dir / "run.sh")],
                              cwd=self.root, env=env, text=True, capture_output=True,
                              timeout=30)
        self.assertIn("bats failure sentinel", proc.stderr)
        self.assertIn("== tiers run: unit bats scenarios ==", proc.stdout, proc.stderr)

    def test_an_interrupt_stops_running_jobs_and_starts_no_more(self):
        self.write_passing_tiers()
        # Two workers: one runs each long job, the other tiers stay queued.
        self.write_tier("unit", """
            from pathlib import Path
            import time
            import unittest
            class First(unittest.TestCase):
                def test_waits(self):
                    Path("unit-started").touch()
                    time.sleep(60)
        """)
        self.fake_bats("""
            from pathlib import Path
            import time
            Path("bats-started").touch()
            time.sleep(60)
        """)
        self.write_tier("scenarios", """
            from pathlib import Path
            import unittest
            class Example(unittest.TestCase):
                def test_was_queued(self):
                    Path("scenario-started").touch()
        """)
        proc = subprocess.Popen([shutil.which("bash"), str(self.test_dir / "run.sh")],
                                cwd=self.root, env=self.gate_env(2), text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 20
            while not all((self.root / name).exists()
                          for name in ("unit-started", "bats-started")):
                self.assertLess(time.monotonic(), deadline, "the jobs never started")
                time.sleep(0.02)
            proc.send_signal(signal.SIGINT)   # to the runner alone, not its children
            output, _ = proc.communicate(timeout=20)
        finally:
            proc.kill()
            proc.wait()
            proc.stdout.close()
        self.assertEqual(proc.returncode, 130, output)
        self.assertFalse((self.root / "scenario-started").exists())
        self.assertNotIn("Traceback", output)


class ReadmeNamesBatsAsRequired(unittest.TestCase):
    def test_requirements_section_names_bats(self):
        with open(README) as fh:
            text = fh.read()
        section = text.split("## Requirements", 1)[1].split("\n## ", 1)[0]
        self.assertIn("bats", section)


if __name__ == "__main__":
    unittest.main()
