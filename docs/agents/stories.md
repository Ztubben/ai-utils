# Stories, selection and topology — module notes

Notes for `lib/ralph_story.py`, `lib/ralph_select.py`, `lib/ralph_iterate.py`, and the Story-is-the-unit-of-the-pull-request topology (PRD #69). Read this before changing those modules; it is part of
`AGENTS.md` (the root file is the index), split out so an agent loads only the notes
for the code it touches. Add a new learning here, in the file that owns it.

- A "story" is a GitHub issue in `gh issue view --json number,title,labels,body` shape
  (labels as `{"name": ...}` objects); `lib/ralph_story.py` normalizes labels (accepts
  objects or plain strings) and is the canonical story-format checker the selection engine
  builds on. Fixtures for story-shaped logic live under `test/fixtures/stories/`.
- **Criteria never wait on the pull request** (#194): `validate_story` reports a criterion that
  depends on the pull request as an error on an AFK Story and as `StoryResult.warnings` (which
  never change `ok` or the exit code) on a HIL Story. Only checkbox items under
  `## Acceptance Criteria` are read, so the Bench Test Procedure may say "attach to the PR".
  Quoted and backticked wording is ignored, as are code names such as "the PR body builder":
  this repository's own Stories talk about pull requests all the time. "Attached" with no
  destination counts only when it is evidence that is attached ("screenshots attached"), never
  "no debugger is attached".
- `lib/ralph_select.py` is the pure selection engine (`normalize` → `select_next` →
  `Action`). It reuses `ralph_story`'s field extraction but owns ordering (optional prio
  ascending — absent prio sorts last — ties by lowest issue number, FIFO) and dependency
  satisfaction. The scan must request the
  gh `state` field. Active Stories (`state:in-progress` or `state:in-review`) resume
  before any Ready Story starts. A `Depends on:` edge is satisfied only when the
  referenced issue is
  closed (an AFK dep once merged, a HIL dep once bench-verified — both surface as closed).
  Don't confuse gh's `state` (OPEN/CLOSED) with the `state:` label (ready/in-progress/…).
  Backlog fixtures (JSON arrays of gh-shaped issues) live under `test/fixtures/backlogs/`.
  `select_next` / `next_action` accept a caller-supplied `claimed` set (#136);
  those issue numbers are excluded from both resume and ready selection without
  changing dependency satisfaction or the circuit breaker's global halt. The
  CLI accepts `--claimed-issues NUMBERS` (comma or whitespace separated); the
  Tick reads the Claim refs and supplies the set, keeping selection pure.
  A claimed PRD in the set also excludes every Story whose `Parent:` it is
  (one Slot per Feature, #141; see `docs/agents/tick.md`).
- **The dry-run graph** (`lib/ralph_graph.py`, pure). `ralph --dry-run` draws it after the action
  when stdout is a terminal or with `--graph`; the Tick captures stdout, so it always gets the
  action alone. `plan` numbers the Stories by replaying `select_next` on a copy of the backlog,
  so a change to selection changes the graph with it: never add an ordering rule there. It assumes
  every pick succeeds and that claimed Stories finish after the first pick; a HIL Story stops at
  `awaiting-bench` unless the bench verifier is an agent. A live dry run without `--remote-claims`
  skips *every* live Claim, Slot 1's too (a person is not a Slot), and only warns when origin
  cannot be read. `--claimed-issues` (even empty, as preflight passes it) stands in for that
  read. Covered by `test_graph.py` and `test_claim.py`.
- `lib/ralph_iterate.py` holds the deterministic seams of one iteration: `branch_name`/
  `slugify` (pure — story branch from `branch_pattern`, `{issue}`/`{slug}` substituted),
  `resolve_topology` (#70, PRD #69 — the two names one Story has: the working branch it
  commits on and the base its pull request targets; `resolve_branch` is the first half.
  Every Story works on its own story branch, Orphan or Feature; **only the base differs**,
  an Orphan Story's being `branching.base` and a Feature Story's its Feature branch from
  `feature_pattern` over the PRD issue. Resolved together on purpose — a caller that
  computed them apart could push one Story's branch and open its pull request against
  another Story's base. `--branch-name` still prints one branch name by default, so
  existing callers are untouched, and reports the base under `--base`) and
  `run_gating` (shells the configured steps in order, fail-fast, captures stdout+stderr,
  returns a `GatingResult`). `--run-gating` is low-verbosity: passing steps print only a
  check line, a failing step's output goes to stderr. A step with `runs: github` (#216,
  `ralph_config.deferred_steps`) is never run: `GatingResult.deferred` lists its name and
  the CLI prints it as deferred, never as passed. The prompts that change code (iterate,
  respond, arbitration, conflict) forbid running its command; `DEFERRED_STEP` in
  `test/scenarios/contracts.py` guards that sentence and needs it on one line. The judgment-heavy TDD itself lives
  in the checked-in **agent prompt** `prompts/iterate.v1.md`; a unit test drift-guards its
  required directives (red/green, off-target HAL, gating, `{issue}`/`{slug}`, never touch
  base/main, HIL not HITL). Gating-config fixtures live under `test/fixtures/gating/`.
- **The Story is the unit of the pull request** (PRD #69, #70–#77). Read ADR-0006's
  *Amended* bullets before touching branching, completion, or round counting: a Feature's
  Stories no longer share a working branch or a pull request, so the Negotiation Round
  budget is counted on the **Story** (`ralph_review.rounds_disputed(comments)`, off the
  recorded review results) and never on the pull request (#72) — the old count was the
  *Feature's*, and a live deployment escalated a Feature's third Story at `max_rounds` with
  zero rounds against it. The physical gate moved with the topology: `ralph_feature.
  unverified_hil_stories` refuses a Feature integration while any of its HIL Stories is
  open, naming each, and the live CLI **fails closed** on a backlog it cannot read (#74).
  `branching.rescue_pattern` and the feature-branch boundary record are gone (#75).
