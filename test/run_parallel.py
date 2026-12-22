"""Schedule the green gate's independent jobs under one worker limit."""
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from itertools import zip_longest
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest


TEST_DIR = Path(__file__).resolve().parent
TIER_NAMES = {"unit": "unit tests", "bats": "bats orchestration tests",
              "scenarios": "scenario tests"}


def test_cases(suite):
    if isinstance(suite, unittest.TestSuite):
        for item in suite:
            yield from test_cases(item)
    else:
        yield suite


def has_class_fixtures(cls):
    for name in ("setUpClass", "tearDownClass"):
        method = getattr(cls, name)
        default = getattr(unittest.TestCase, name)
        if getattr(method, "__func__", None) is not default.__func__:
            return True
    return False


def discover(tier, destination):
    # The unit and scenario trees can contain modules with the same name.
    # This function runs in a separate interpreter for each tier.
    directory = str(TEST_DIR / tier)
    loader = unittest.TestLoader()
    suite = loader.discover(directory, pattern="test_*.py", top_level_dir=directory)
    if loader.errors:
        print("\n".join(loader.errors), file=sys.stderr)
        return 1

    groups = defaultdict(list)
    for case in test_cases(suite):
        cls = type(case)
        module = sys.modules[cls.__module__]
        if hasattr(module, "setUpModule") or hasattr(module, "tearDownModule"):
            group = module
        elif tier == "scenarios" and not has_class_fixtures(cls):
            # One generated class holds most scenario worlds. Split independent
            # methods so those worlds can run in parallel too.
            group = case.id()
        else:
            group = cls
        groups[group].append(case.id())

    if not groups:
        print(f"test/run.sh: no tests found in {tier}", file=sys.stderr)
        return 1

    # A file, because importing the tests may print or warn on either stream.
    Path(destination).write_text(json.dumps(list(groups.values())))
    return 0


class Children:
    """The running jobs, so an interrupt can stop them and start no more."""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = set()
        self.stopping = False

    def start(self, command, env):
        with self.lock:
            if self.stopping:
                raise OSError("interrupted before it started")
            proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True,
                                    errors="replace")
            self.running.add(proc)
            return proc

    def finished(self, proc):
        with self.lock:
            self.running.discard(proc)

    def stop(self):
        with self.lock:
            self.stopping = True
            for proc in self.running:
                proc.terminate()


CHILDREN = Children()


def run_job(command, env):
    start = time.monotonic()
    # A process a test left behind can still be writing here. That must not
    # cost the gate this job's result, or any later one.
    with tempfile.TemporaryDirectory(prefix="ralph-test-",
                                     ignore_cleanup_errors=True) as directory:
        try:
            proc = CHILDREN.start(command, dict(env, TMPDIR=directory))
        except OSError as exc:
            return 1, str(exc), start, time.monotonic()
        try:
            output, _ = proc.communicate()
        finally:
            CHILDREN.finished(proc)
    return proc.returncode, output, start, time.monotonic()


def python_jobs(tier):
    env = os.environ.copy()
    paths = [str(TEST_DIR / tier)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    with tempfile.TemporaryDirectory(prefix="ralph-discover-") as directory:
        found = Path(directory) / "tests.json"
        rc, output, _, _ = run_job(
            [sys.executable, __file__, "--discover", tier, str(found)], env)
        if rc:
            print(output, end="", file=sys.stderr)
            return [], True
        groups = json.loads(found.read_text())

    jobs = []
    for names in groups:
        command = [sys.executable, "-m", "unittest", "-q", *names]
        label = names[0] if len(names) == 1 else f"{names[0]} and {len(names) - 1} more"
        jobs.append((tier, label, command, env))
    return jobs, False


def worker_count():
    if hasattr(os, "sched_getaffinity"):
        default = len(os.sched_getaffinity(0))
    else:
        default = os.cpu_count() or 1
    value = os.environ.get("RALPH_TEST_JOBS") or str(default)
    if not value.isascii() or not value.isdecimal() or int(value) < 1:
        raise ValueError("RALPH_TEST_JOBS must be a positive integer")
    return int(value)


def main():
    try:
        workers = worker_count()
    except ValueError as exc:
        print(f"test/run.sh: {exc}", file=sys.stderr)
        return 2

    tiers = ["unit"]
    bats = sorted((TEST_DIR / "bats").glob("*.bats"))
    if bats:
        tiers.append("bats")
    if (TEST_DIR / "scenarios").is_dir():
        tiers.append("scenarios")

    failed = False
    jobs_by_tier = {}
    for tier in tiers:
        print(f"== {TIER_NAMES[tier]} ==", flush=True)
        if tier == "bats":
            jobs_by_tier[tier] = [(tier, "bats", ["bats", *bats], os.environ)]
        else:
            jobs_by_tier[tier], discovery_failed = python_jobs(tier)
            failed |= discovery_failed

    # Interleave unit and scenario jobs so both tiers start immediately.
    interleaved = zip_longest(*(jobs_by_tier[tier] for tier in tiers))
    jobs = [job for row in interleaved for job in row if job is not None]
    durations = defaultdict(list)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = {pool.submit(run_job, command, env): (tier, label)
                   for tier, label, command, env in jobs}
        try:
            for future in as_completed(pending):
                tier, label = pending[future]
                rc, output, start, end = future.result()
                durations[tier].append((start, end))
                if rc:
                    failed = True
                    print(f"\n== {tier}: {label} failed (exit {rc}) ==", file=sys.stderr)
                    print(output, end="", file=sys.stderr, flush=True)
        except KeyboardInterrupt:
            # Leaving the pool waits for its jobs, so end them first.
            pool.shutdown(wait=False, cancel_futures=True)
            CHILDREN.stop()
            raise

    for tier in tiers:
        if durations[tier]:
            starts, ends = zip(*durations[tier])
            print(f"== {tier} wall time: {max(ends) - min(starts):.1f}s ==")
    ran = " ".join(tier for tier in tiers if tier in durations)
    print(f"== tiers run: {ran} ==")
    return int(failed)


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--discover":
        sys.exit(discover(*sys.argv[2:]))
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("test/run.sh: interrupted", file=sys.stderr)
        sys.exit(130)
