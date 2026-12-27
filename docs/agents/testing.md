# Test harnesses — module notes

Notes for the tick harnesses, the scenario harness (`test/scenarios/`), incident capture (`lib/ralph_capture.py`) and the terminology guard. Read this before changing those modules; it is part of
`AGENTS.md` (the root file is the index), split out so an agent loads only the notes
for the code it touches. Add a new learning here, in the file that owns it.

- `test/run.sh` unsets the Tick-scoped identity (`RALPH_SLOT`, `RALPH_CLAIM_ISSUE`,
  `RALPH_ITERATION_*`, `RALPH_RUN_ID`) before any tier (#178). `ralph --run-gating`
  runs inside a Tick, and an inherited `RALPH_SLOT` arms the #139 mutation fence for
  every fenced `bin/ralph` call a test makes against its fake origin
  (`REFUSED: claim #57: git ls-remote ...`), so the gate failed on the ambient Tick,
  not the code. A test that needs a Slot sets `RALPH_SLOT` in its own child env.

- Multi-Slot scenarios (#138) declare `slots` and interleave explicit `steps`
  (`tick`, `tick` with `pause: after-claim`, `bench-checkout` or `bench-run`, `resume`, `expire`); the default stays
  Slot 1. All Slots share the real bare remote and locked fake GitHub state.
  The after-claim barrier is in the scripted agent, before any work, and the
  harness suspends the entire Tick process group, including its heartbeat.
  Expiry replaces the real Claim commit by compare-and-swap; it never sleeps
  out a TTL. Cleanup must kill paused groups before removing their worktrees.
  Expiry's `git mktree` must receive explicit empty input (#162): inherited
  agent stdin can stay open indefinitely, hanging the gate while the Slot is
  paused. The open-stdin regression bounds subprocess calls and cleans up the
  paused group even on failure.
  The `claim-held-for-mutation` invariant checks successful issue-related pushes
  and GitHub writes against remote Claim snapshots at the write (holder **and**
  expiry), not end-of-Tick refs, which have usually been released. The bare remote’s
  receive hook observes every accepted update, including partial pushes,
  wildcard refspecs and deletions; reads use the real binary in `SCENARIO_GIT`.
  Claim-ref pushes and harness controls are excluded. `fakes/support.py` shares canonical
  branch naming, write targets and locked log appends. GOTCHA: a call-log entry
  with `tool: git` is a push, never an agent invocation; agent readers must
  exclude both `gh` and `git`. See `docs/scenario-harness.md` for the vocabulary
  and `test_multislot.py` / `test_invariants.py` for deliberate violations.
  `one-bench-agent` (#188) compares the `started`/`ended` times the scripted agent logs. A lost
  Bench Claim makes two runs overlap by design, so that test steps its world by hand.
  GOTCHA: `fakes/agent` runs real git. A test that called it in the gate's own checkout, with a
  barrier that no longer held, committed there and pushed to the real origin; it now refuses to
  work without `SCENARIO_LOG`. Run it only inside a `World` or an empty directory.
  A harness reusing the stateful fake (`SelfHostedWorld.use_fake_gh`) must also
  supply `SCENARIO_GIT`, `SCENARIO_LIB` and `SCENARIO_BRANCHING`.
  The cooperative #64 replay exposes the existing Feature completion pass
  writing without the PRD's Claim; it is a `known_defect` for #140, which owns
  reconciliation Claims. Remove that declaration when #140 makes it green.
  The scripted agent works Feature Stories (#141): it passes the PRD to
  `ralph --branch-name` and, until the Feature branch exists, cuts from the
  configured base's *fresh* tip -- not the Tick's earlier cut -- because the
  fake GitHub refuses (as unemulated) merging a head that is behind its base.
- Base updates (#168): the fake GitHub now has `mergeable`, starts no CI on a conflicting
  head, and reports `baseRefOid` as it was when the head last moved, like GitHub. The world
  options `ci_pending_reads` and `base_moves` make a base move while CI runs
  (`docs/scenario-harness.md`). `test_base_update.py` runs every case for an Orphan and a
  Feature Story. `test_review_update.py` uses real git repositories, because whether a merge
  conflicts and which patches are equal are git's answers.
- Red CI (#228): the world options `ci_red_heads` and `ci_log`, the `repair` phase and its
  prompt contract, and `test_red_ci.py`. `test_review_repair.py` reuses the git repository of
  `test_review_update.py`, with a `gh` that keeps the Story's comments and labels.
- A conflict launches an agent (#219). Any unit harness that drives `update` over a conflict must
  patch `ralph_agent.launch_role`, as `Updates` in `test_review_update.py` does, or the test
  launches the **real** provider in its temporary repository. In a scenario the phase is
  `conflict`; `one-attempt-per-conflict` reads the logged head and `Base commit:`.

- Fencing a takeover in a scenario (#139) needed three harness seams. (1) A **step**
  may carry its own `agents`, merged over the world's for that Tick: an agent reads its
  behaviour from the environment of the Tick that launched it, so this is the only way
  one Slot's agent behaves differently from another's. (2) A world may put a Slot on
  another **machine** (`"machines": {"2": "b"}`): its own clone of the same remote.
  Not optional for a takeover — the Slots of one machine are worktrees of one clone, so
  Slot 2's `--resume` died on `fatal: '<story branch>' is already used by worktree at
  …slot-1`. ADR-0008 rejected separate clones because detaching on release removes that
  refusal, but a takeover is exactly the case where the previous holder never released
  and so never detached; cross-machine is the ADR's own takeover case.
  (3) `claim-held-for-mutation` exempts the **token ledger** (matched on
  `ralph_ledger.LEDGER_MARKER`): the row is written after the invocation it accounts
  for, so no Claim covers it and no dispatcher fence could reach it either — fencing
  the launch would not have helped. Both exemption and `machines` are seen red in
  `test_invariants.py` / `test_multislot.py`, and the world is verified red by taking
  `--park-story` out of `bin/ralph`'s `RALPH_FENCED`: Slot 1 then parks the Story Slot 2
  is working and the invariant catches it.

- Claim plumbing (#136) in the logging git mocks answers object ids for `mktree` /
  `commit-tree` and a Claim namespace that **remembers the pushes it accepted**: a
  claim push touches a file under the mock common dir, `ls-remote` answers the fixed
  object id for a name that file exists for, and `show` renders that id as this Slot's
  own unexpired lease. It deliberately proves no coordination semantics: `test_claim.py`
  uses real git and independent clones against a bare remote for acquisition races,
  holder reporting and stale deletion, and the real Tick for Claim lifetime, selection
  and detachment. GOTCHA (#139): the namespace used to answer *empty*, which the fence
  read as a Claim this Tick had taken and lost (`RALPH_CLAIM_ISSUE`, F-1), so every tick
  in both harnesses ended at its first write with "Claim lost" — a mock that accepts a
  claim push must be able to answer for it afterwards. GOTCHA: `test_orchestrate.py`
  builds its mocks as `textwrap.dedent` of a Python string, so a `\t` or `\n` meant for
  the mock's own `printf` has to be written `\\t` / `\\n`. Unescaped, the newline ends
  the line at column 0, `dedent` then finds no common indent and strips nothing, and the
  shebang keeps its leading spaces: every `git` call dies with `Exec format error`, which
  surfaces as the unrelated "is not a git repository, so it has no slot".

- The tick harness (`test/unit/test_orchestrate.py`) mocks `git ls-remote --exit-code --heads
  origin <branch>` from `TickHarness.set_remote_branches(...)` — unpinned means "origin has
  none", which is what an unstarted Feature looks like, so a Feature Story's first green
  iteration creates its Feature branch. `TheStoryIsTheUnitOfThePullRequest` (#77) drives
  PRD #69's whole topology through `bin/ralph.sh` offline. GOTCHA: the Feature completion
  pass's gating steps shell `make` (from `full.yml`), so a test that expects the pass to
  reach `gh pr create` must call `harness.mock_make()` — otherwise gating fails and the
  blocker path runs instead, which looks like "nothing happened".
- GOTCHA (tick tests, #134) — a tick runs in a **Slot**, a worktree of the clone, so a harness
  whose `git` is a logging mock must answer enough of it: `worktree list --porcelain` (one
  `worktree <main>` line, the clone's main worktree, which is what `ralph_tooling` and
  `ralph_pointer` resolve against too), `worktree add` (make the directory, a `.git` file
  pointing at an admin dir, a `commondir` leading back, and the config visible inside),
  `rev-parse --git-common-dir` and `rev-parse --show-toplevel` (which working tree the caller
  stands in: reuse accepts a Slot only when it is a worktree *root*, so a mock that answers
  the superproject for the Slot's own path makes every second tick refuse it). Both mocks
  answer those from the **environment**
  (`RALPH_MOCK_SUPERPROJECT`, `RALPH_MOCK_COMMON_DIR`) rather than `$PWD`: a tick is launched
  with a `cwd=`, which does not update `$PWD` for the mock, and the tick then `cd`s again into
  its Slot. The harnesses also pin `RALPH_SLOT_DIR` inside the throwaway tmpdir — the
  conventional Slot path is a *sibling* of the repository, which a `tmp`-scoped cleanup would
  not own — and strip the inherited `RALPH_SLOT`. On real git (`story_branch.bats`,
  `test_slot.py`, the frozen-tooling world) there is nothing to mock, but every assertion
  about a checked-out branch, a merge in flight or a dirty tree belongs to the Slot
  (`$SP.ralph-slot-1`), not to the operator's checkout.
- GOTCHA (tick tests) — the tick test harnesses (`test_orchestrate.py`, `test_freshness.py`,
  `orchestration.bats`) mock `claude`/`gh`/`git` on PATH but build their env from
  `os.environ`. When the suite is run *from inside a Ralph iteration* (the normal case — Ralph
  works its own repo), that environment already carries `RALPH_CLAUDE=/path/to/real/claude` and
  `RALPH_ITERATION_*` from the tick that launched the agent. Inherited, they make the
  tick-under-test launch the **real** claude CLI: a nested agent session, tests that hang for
  minutes and then fail with zero mock-claude calls, and the nested session's own `git` calls
  polluting `$RALPH_LOG`. The harnesses now pin `RALPH_CLAUDE=claude` (so PATH resolves the
  mock) and strip the inherited `RALPH_*` knobs. Any new harness that shells out to `bin/ralph.sh`
  must do the same.
- `test/scenarios/` is the **scenario harness** (#87, PRD #85): the real `ralph --run` Tick,
  repeated up to a budget, against a world that keeps state. `harness.World` builds a real git
  checkout with a local **bare remote**, puts `fakes/gh` (stateful GitHub, one JSON state file)
  and `fakes/agent` (scripted provider, installed as both `claude` and `codex`) on PATH, and
  `run_scenario` ticks until every Story in `expect` reaches its terminal state. A scenario is
  data in `worlds/*.json` (config, starting issues, CI rollup, profile per role, Tick budget,
  expected states); `test_scenarios.py` generates one test per world. GOTCHAS: (1) the fake
  **fails closed** -- an unemulated subcommand, flag, `--json` field or API route exits 64 and
  is flagged `unemulated` in the call log, and `check_calls` fails the scenario on it, because
  the Loop swallows some gh failures (`2>/dev/null`) on purpose. Extend the fake for a new call;
  never loosen it (#149 added `issue create` and `issue edit --body`). (2) `headRefOid` is **never stored**: it is read from the bare remote when
  asked, so a pushed commit moves the PR exactly as on GitHub; a merged PR keeps its merge-time
  head. `pr merge` is plumbing on the remote and refuses (unemulated) a head that does not
  contain its base. (3) Ralph posts reviews as `COMMENT`; the fake refuses APPROVE/
  REQUEST_CHANGES on its own PR as GitHub does. (4) The agent tells its role from the launch
  flags (`--permission-mode plan` / `--sandbox read-only` = review) and records argv + the full
  prompt in the call log; profiles live in `fakes/agent` `PROFILES`. (5) The World strips every
  inherited `RALPH_*`/`GIT_*`/`GH_*` variable and each adapter's `binary_env` -- the same
  tick-harness gotcha as below.
  **Loop invariants** (#88) live in `test/scenarios/invariants.py`: a fixed, named list that
  `run_scenario` evaluates after **every** Tick via `Watch` (which remembers branch heads between
  Ticks). No scenario declares them. Records are read with `ralph_review`'s own parsers over
  every commit object the remote ever received (`cat-file --batch-all-objects`, so a squashed,
  deleted branch's heads still count). The invocation limit is `limits.max_attempts + 2 *
  review.max_rounds`, plus `2 * review.max_rounds` per distinct human arbitration (#227), read from the world's `.ralph.yml`. `test_invariants.py` holds one
  hand-built violating world per invariant -- add one with any new invariant.
  Negotiation profiles (#89): reviewers `cooperative` (approve), `strict-once` (request changes in
  round 1, then approve), `strict` (uphold F-1 every round); implementation `cooperative` (fix
  commit on the local Story branch + `accepted`; Ralph pushes) and `dispute-all` (no change,
  `disputed` with evidence). A world may carry `known_defect: {story, invariant, why}`: it is
  committed red ahead of its fix, the test asserts it fails **on that invariant**, and it fails
  loudly once it passes so the fixing Story must remove the declaration.
  Replays (#91): a world with `github.capture` may `rewind_to` an ISO moment (drops every
  comment/review/thread item created later; the fake's clock moves past it) and set `labels`
  as they were then. `replay_64_*` replays autopilot_controller #64 / PR #94 from a **redacted**
  capture (`ralph --capture --redact`). `Watch` baselines the starting world's records, so a
  capture's production history never counts against the scenario.
  **Prompt contracts** (#92) are `test/scenarios/contracts.py`: required and forbidden phrases
  per phase (iteration, review, response, arbitration), checked as the `prompt-contract`
  invariant against the prompt each scripted agent *received* -- template plus bundle, because
  the PR #94 defect was in the composition. Since #92 `build_context` emits its read-only /
  no-mutation line only for `for_role="review"`, beside the later-round scope directive.
  **Profiles and the matrix** (#93): `fakes/agent` `PROFILES` adds `literal-noop`, `empty-usage`
  (no output, zero usage), `invalid-output` (malformed contract JSON; an iteration that claims
  done without work), `session-limit` (the CLI's own limit line, exit 1, no transcript),
  `commit-no-push` and `amend-history` (git misbehaviours; a reviewer cannot commit, so under
  those it reviews cooperatively). `agents` may name a **phase** (`iteration`/`review`/
  `response`/`arbitration`) as well as a role; the phase wins. A world's `matrix: {slot:
  {profile: {expect, why, known_defect?}}}` is expanded by `harness.variants` into one test per
  pair. `known_defect` names the open issue and either the `invariant` it breaks or a `failure`
  substring. An expected `in-progress`/`in-review` (`invariants.NON_TERMINAL`) is how a pair
  declares "no progress by design" (session limit); the terminal invariant exempts exactly those.
- `lib/ralph_capture.py` is **incident capture** (#90, PRD #85): `ralph --capture STORY [--out
  DIR]` writes `DIR/story-N.json` in the fake gh's state format -- the Story (labels, comments),
  its PRD when it has a `Parent:`, its newest Ralph-managed PR of any state (comments, REST
  reviews, inline threads, rollup split into per-head statuses + CI checks) and a `git` block.
  Pure `to_state(...)`; `capture(number, cwd)` does only reads (view/list/GET API, `git fetch`).
  GOTCHAS: (1) **no git content is captured**, only the first-parent commit chain merge-base..head
  (oids + subjects): a world with `github.capture` rebuilds a synthetic chain of that shape on
  its own base (which carries the scenario `.ralph.yml`) and `harness.translate_oids` rewrites
  every captured id, whole or abbreviated to 7+, to its replay commit -- plain text substitution,
  so the harness still never parses markers. (2) Comment database ids come from the comment
  `url`, review ids from the REST reviews route (`gh --json` has node ids only). (3) REST lists
  are read with `?per_page=100`; the fake accepts only that query string.
- `test/unit/test_terminology.py` is the repo-wide **docs/terminology guard**: CONTEXT.md's
  `## Language` section is the single glossary (parsed from its `**Term**:` headings), and no
  shipped surface (README/CONTEXT/AGENTS, `docs/`, `prompts/`, `skills/`, `bin/`, `lib/`,
  `schema/`) may contradict it. `ralph/` (the build harness) and `test/` are excluded. It judges
  **paragraphs and sentences, not lines**, because markdown claims wrap; that is what makes the
  stale-invariant check work at all (a guard describing its own forbidden phrasing would trip it). Two escape hatches, both deliberate: a never-`ai-utils`
  sentence is fine when it scopes itself to the submodule mount or names the target repository
  (ADR-0001 amendment), and a doc may spell HITL only in a forbidding context (`never HITL`,
  `_Avoid_: HITL`). New Feature vocabulary goes in CONTEXT.md **and** in this guard's term list.

- Reconciliation scenarios can pause at `issue-view` with an `issue` number.
  The fake pauses before acquiring its state lock so the other Slot remains
  free to use GitHub. The empty-run invariant excludes the blocked-to-review
  label change: Human Arbitration reopens existing work without claiming a
  new Implementation Agent invocation.

- `ai-utils`' own `test` step is `runs: github` (#217): inside an Iteration run targeted
  tests only, and leave the whole gate to the pull request's check. The next note applies
  to a repository whose gate is local, or to a person running it by hand.

- When running the whole gate from inside an Iteration (#171), remove the
  enclosing `RALPH_SLOT` and `RALPH_CLAIM_ISSUE` from the test process environment
  (`env -u RALPH_SLOT -u RALPH_CLAIM_ISSUE bin/ralph --run-gating`). Several CLI
  harnesses inherit the environment: otherwise their isolated repositories and
  logging mocks are asked to verify synthetic issues' Claims under the enclosing
  Iteration's Slot, producing
  unrelated exit-21 failures and unexpected `git ls-remote` calls. Claim and
  Tick tests set their own Slot/Claim environment; do not disable their fences.

- Review Slot regressions (#176) use `slot-fix` / `slot-rewrite`: these profiles
  commit in the current checkout without checking out a branch themselves.
  The cooperative responder selects the branch, which hides a detached-Slot
  launch defect. `test_review_slot.py` starts the next Tick with a stale local
  branch and reviewed remote head, and tests response, arbitration, checkout
  refusal and retry after refused or failed arbitration against real git.

- **Parallel green gate** (#179). `test/run.sh` defaults to one test worker per
  available CPU, using the process's CPU affinity when available. Unit and
  scenario jobs share that pool with bats. A job runs in its own process with
  a private `TMPDIR`. Keep test-owned files under that directory, and use
  OS-assigned ports for tests that need a listener. Unit tests run by class.
  Independent scenario methods can run separately, while classes and modules
  with shared fixtures stay together. The gate prints failed job output and
  reports which tiers ran. Use `RALPH_TEST_JOBS=1 test/run.sh` to debug with the
  original serial discovery order, or set a positive worker count to match the
  machine running the gate. A scenario that prepares a complete Negotiation
  Round sequence in a single Tick needs enough review-window time for its
  Git and fake GitHub calls when other tests run alongside it.
  An empty Python tier fails the gate, and an interrupt stops running jobs and
  exits 130.
  GOTCHA (#195): start a background gate with SIGINT and SIGQUIT at their
  defaults. A job started with `&` from a non-interactive shell ignores both,
  every child inherits that, and the interrupt tests in `test_gate`,
  `test_reclaim` and `test_reclaim_safety` fail. A fake that hangs until it is
  interrupted must `exec sleep`: Bash looping over short sleeps swallows a SIGINT
  that lands just as a sleep ends, so it hangs now and then under load.
- Harness barriers (#180) use `test/scenarios/fakes/support.py`'s `wait_until`
  with a monotonic deadline; `SCENARIO_WAIT_TIMEOUT` bounds fake resume waits
  (default 300 seconds). A harness pause names its Slot and requested pause
  point on timeout. Claim expiry tests replace leases by compare-and-swap;
  heartbeat expiry advancement patches the clock in-process while keeping real
  git renewals. Process tests wait for observable events with deadlines, never
  sleep out a lease.
- **Gate wall time** (#175). The gate is CPU-bound: about 1100 CPU-seconds, mostly
  starting short `python3`, `git` and Bash processes, spread over many tests. Adding
  workers beyond the CPUs does not help; making a CLI call cheaper to start does.
  `ralph_config` therefore imports `jsonschema` only when it validates (a test pins
  it). The CI job has a `timeout-minutes`, also pinned, in `test_self_hosting.py`.
  Measurements are in `docs/evidence/175/ci-times.md`.
- **The Bench Agent in scenarios** (#185): `fakes/agent` recognises the `bench` phase by its prompt
  and uses role `bench` for the profile. `bench_passing` reports the commit it finds checked out,
  so a Tick that forgot to detach at the anchor gets its report refused.
  `test/scenarios/test_bench.py` covers Orphan, Feature, retry and `verifier: human`, (#186)
  Feature rework after a `fail` and a person's step, and with the `bench-soak` profile a
  `continuing` run (#187): the test moves the recorded `next_check` into the past instead of
  waiting. An agent call logs `checkout`, the commit the Tick had checked out at launch, before
  the behaviour moves it.
