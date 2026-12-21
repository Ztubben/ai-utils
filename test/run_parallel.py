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


def discover(tier):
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

    print(json.dumps(list(groups.values())))
    return 0


def run_job(command, env):
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ralph-test-") as directory:
        try:
            result = subprocess.run(command, env=dict(env, TMPDIR=directory),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace")
        except OSError as exc:
            return 1, str(exc), start, time.monotonic()
    return result.returncode, result.stdout, start, time.monotonic()


def python_jobs(tier):
    env = os.environ.copy()
    paths = [str(TEST_DIR / tier)]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    rc, output, _, _ = run_job([sys.executable, __file__, "--discover", tier], env)
    if rc:
        print(output, end="", file=sys.stderr)
        return [], True

    jobs = []
    for names in json.loads(output):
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
        for future in as_completed(pending):
            tier, label = pending[future]
            rc, output, start, end = future.result()
            durations[tier].append((start, end))
            if rc:
                failed = True
                print(f"\n== {tier}: {label} failed (exit {rc}) ==", file=sys.stderr)
                print(output, end="", file=sys.stderr, flush=True)

    for tier in tiers:
        if durations[tier]:
            starts, ends = zip(*durations[tier])
            print(f"== {tier} wall time: {max(ends) - min(starts):.1f}s ==")
    ran = " ".join(tier for tier in tiers if tier in durations)
    print(f"== tiers run: {ran} ==")
    return int(failed)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--discover":
        sys.exit(discover(sys.argv[2]))
    sys.exit(main())
