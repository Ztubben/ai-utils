# CI times of the `test` job, before and after (#175)

The job is about twice as fast as on PR #174, but it is **not reliably under 10
minutes**: one of the five runs below was. What still dominates is named at the end.

## Per tier

Before, the tiers ran one after another. Since #179 they share one worker pool and
overlap, so the "after" tier times do not add up to the job time.

| Run | Unit | bats | Scenarios | Whole job |
|---|---|---|---|---|
| **Before**: PR #174 (run 40382201742) | 532 s | 91 s | 754 s | **23m21s** |
| After: `main` at 7c4f5a4 (run 51083196593) | 651 s | 57 s | 488 s | 11m11s |
| After: `main` at 3d28208 (run 51085275642) | 663 s | 56 s | 498 s | 11m20s |
| After: `main` at e95124e (run 51087239197) | 427 s | 36 s | 323 s | **7m41s** |
| After: #168's branch at 93ec998 (run 51116250106) | 763 s | 51 s | 607 s | 13m01s |
| After: #168's branch at 6fec473 (run 51117909765) | 582 s | 40 s | 461 s | 10m36s |

These are the CI runs of 2026-12-22 that contain #179, #180, #181 and #182. None
contains this Story's own change, whose first CI run is on its pull request. The
suite is nearly the same in all five, so most of the spread between 7m41s and
13m01s is probably differences between runners; that was not measured.

## What still dominates

CPU time, not waiting. A full local gate used about 1100 CPU-seconds (885 user, 222
system) over 367 jobs, against 4 CPUs on the CI runner. No single test dominates: the
longest job took 70 s with 16 workers.

The time goes to starting many short processes. Eight of the heaviest modules
(`test_orchestrate`, `test_claim`, `test_reclaim`, `test_reclaim_safety`,
`test_frozen_tooling`, `test_multislot`, `test_review_slot`,
`test_reconciliation_claims`) started 5612 Python processes. Those used 231 of the
modules' 380 CPU-seconds; `git`, Bash and the rest used the remainder. 3740 of them
loaded `jsonschema`, which costs roughly 35-40 ms each time.

This Story makes `lib/ralph_config.py` import `jsonschema` only when it validates a
config. In the same eight modules:

| | Before | After |
|---|---|---|
| Processes that load `jsonschema` | 3740 | 2737 |
| CPU time | 380 s | 343 s |

That is about 10 % less CPU in those modules. It may not be enough by itself to bring
a slow runner under 10 minutes. The next candidates are the 2737 processes that do
validate `.ralph.yml` again on every call within one Tick, and splitting the tiers
over several CI jobs.
