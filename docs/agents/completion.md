# Completion, Handoffs and failure — module notes

Notes for the plan → run completion stages (`lib/ralph_afk.py`, `lib/ralph_hil.py`), `lib/ralph_handoff.py`, `lib/ralph_failure.py`, and what counts as an Attempt. Read this before changing those modules; it is part of
`AGENTS.md` (the root file is the index), split out so an agent loads only the notes
for the code it touches. Add a new learning here, in the file that owns it.

- Stage completion that has side effects (merge/close/PR) follows a **plan → run** split:
  a pure planner returns the ordered git/gh commands as argv lists (unit-test the plan +
  its safety guards), and `run_plan` executes them fail-fast against git/gh on PATH
  (integration-test the CLI with mock `git`/`gh` scripts that log argv, prepended to PATH).
  `lib/ralph_afk.py` does AFK auto-merge: `afk_complete_plan` refuses (ok=False, no
  commands) when base is `main`, the story is not `type:afk`, or afk_merge is unknown;
  otherwise emits push → `gh pr create` (body `Closes #N`) → `gh pr merge --{method}` →
  `gh issue close`. `afk_merge` (merge|squash|rebase) maps 1:1 to the `gh pr merge` flag.
  Closing the issue is what makes `ralph_select` count the dep satisfied — the two connect
  through gh CLOSED state, not a shared call.
- `lib/ralph_hil.py` is the HIL sibling of `ralph_afk.py` (same `Plan`/`run_plan`/CLI shape):
  `hil_complete_plan` refuses when the story is not `type:hil`; otherwise
  emits push → `gh pr create` (body **Refs #N**, never `Closes #N`) → `gh issue edit
  --add-label state:awaiting-bench --remove-label state:in-progress`. It **never** emits a
  `gh pr merge` or `gh issue close`: the human bench-verifies and merges the clean diff. The
  issue therefore stays OPEN, so `ralph_select` keeps its dependents ineligible until a human
  closes it (bench-verified) — the inverse of the AFK path, and the key AC for US-007.
- `lib/ralph_handoff.py` is the checkpoint/resume seam (ADR-0004, Ralph never compacts):
  same `Plan`/`run_plan`/CLI shape. `handoff_plan` emits `git add -A` → `git commit
  --allow-empty` → `git push` the story branch → `gh issue comment` carrying
  `HANDOFF_MARKER` + summary (story stays state:in-progress, so selection resumes it).
  `resume_plan` refuses a non-`state:in-progress` story and emits `git fetch` +
  `git checkout <branch>`. Both refuse a working branch of `main` (a base of `main` is fine); neither references base,
  so the base branch is untouched. The comment marker is how a context-full checkpoint
  stays distinct from a failed Attempt: `non_handoff_comments` filters checkpoints out,
  and that is what US-009's attempt counter must operate on. The judgment-heavy "when to
  checkpoint / never compact" discipline lives in the checked-in prompt
  `prompts/handoff.v1.md` (drift-guarded).
- `lib/ralph_failure.py` is the failure-handling seam (US-009, ADR-0004): same
  `Plan`/`run_plan`/CLI shape. A failed **Attempt** is recorded as an issue comment
  carrying `ATTEMPT_MARKER`; `count_attempts` is built on
  `ralph_handoff.non_handoff_comments` so a checkpoint is never counted. `attempt_plan`
  posts one terse comment and, when the Attempt reaches `limits.max_attempts`, also
  emits `gh issue edit --add-label state:blocked --remove-label state:<current>`
  (`plan.blocked`/`plan.attempt_no` report the outcome). `circuit_breaker_plan`
  normalizes the backlog via `ralph_select.normalize`, counts open `state:blocked`
  stories, and when `>= limits.circuit_breaker` applies `needs-human` to the highest-
  numbered blocked story + tags `notify.github` — which halts the loop because
  `ralph_select.breaker_tripped` treats needs-human **on a `state:blocked` story** as HALT
  (tie AC "loop halts" back to select). CLI: `--record-attempt STORY REASON [CONFIG]`,
  `--check-breaker [BACKLOG] [CONFIG]`. **Parking** (#114): needs-human on any *other*
  story parks it alone — selection drops it from resume and start and goes on; it spends
  no Attempt and the breaker never counts it (it is not `state:blocked`). The iteration
  asks for it with a final `RALPH-NEEDS-HUMAN: <what the human must do>` line
  (`RALPH_NEEDS_HUMAN_MARKER`), which `run_iteration` reads as `RC_NEEDS_HUMAN` (20, ahead
  of the done-signal) and the tick turns into `ralph --park-story` (`park_plan`: a
  `<!-- ralph:parked -->` comment tagging `notify.github`, then the label; a story already
  on needs-human gets nothing, so the human is tagged once per parking). A park that fails
  ends the tick, because resume-first would relaunch the story at once. GOTCHA: the split
  is read from labels alone, so selection stays one backlog read — the breaker only ever
  marks a blocked story, so a breaker halt and a park cannot be confused. Removing the label
  resumes the story in the state it kept. `#132` replays as
  `test/scenarios/worlds/needs_human_parks_one_story.json`, whose fake agent gives one Story
  its own profile via `agents.stories`.
  **Idle Handoffs and unparking** (#111). The tick records the Story branch's **tree**
  before an iteration (`refs/heads/$STORY_BRANCH^{tree}`; needs #121's resolution). A clean
  exit that wrote a Handoff but left the tree unchanged is an idle Handoff: `ralph
  --record-idle-handoff` posts an `<!-- ralph:idle-handoff -->` count, and at
  `limits.max_attempts` in a row (`count_idle_handoffs` reads newest first, passes over
  Ralph bookkeeping, and stops at a human comment, an Attempt or a parking) it parks the
  Story via `park_plan`, quoting the latest Handoff. GOTCHA: compare trees, not commits:
  `ralph --checkpoint` always commits (`--allow-empty`), so a do-nothing Handoff still
  moves the head. `ralph --unpark-stories` runs at the end of every tick: a parked Story
  (not the breaker's mark) whose latest `<!-- ralph:parked -->` comment is followed by a
  comment without a `<!-- ralph` prefix -- a human's answer -- loses `needs-human`. Ralph posts
  with the operator's credential, so the author cannot tell them apart; the marker can.
  A conflicting freshness merge (#121) parks the Story too, naming the paths, instead of
  spending Attempts on a conflict only a human can resolve. #162 replays as
  `idle_handoffs_park_a_hil_story.json` (red: 25 relaunches in one tick). The judgment-heavy "fail fast, don't thrash; re-attempt a kicked-back
  state:ready HIL story with a NEW failing test on a fresh PR" discipline lives in
  `prompts/failure.v1.md` (drift-guarded). `reset_on_block_plan` no longer rewinds
  anything (#75, PRD #69): with per-Story branches a blocked Story's work is quarantined
  from its siblings by construction, so the plan is push-its-own-branch → demotion comment
  naming that branch and the reason → `state:blocked`, never `--force`. An Orphan Story
  keeps the empty-plan behaviour and the caller's `attempt_plan` demotion.
- **Only a Handoff makes stopping short partial progress** (#95, ADR-0004): the tick counts the
  Story's Handoffs (`ralph --count-handoffs`, `ralph_handoff.count_handoffs`) before and after
  each iteration; a clean exit with no done-signal **and** no new Handoff is recorded with
  `--record-attempt`, so `limits.max_attempts` blocks it. Inside a review window,
  `await_review(..., record_attempt=)` is offered every retryable failure; the CLI charges an
  Attempt only for invalid output (exit 17 -- a model that answered nothing usable; an
  infrastructure failure, exit 12, stays a free retry per #61) via
  `ralph_failure.record_attempt`, and a blocking one ends the wait `BLOCKED` (exit **19**),
  which the tick handles like an escalation. A head whose CI finished red is the other
  Attempt spent in a window (#228): one per head, recorded by `ralph_review_repair`
  itself whether or not the repair worked. Before this, autopilot_controller #72 ran 41
  handoff-less iterations and 15 empty reviews with nothing recorded.
  The same rule covers the other ways a run can stop short without being forgotten: a
  done-signal whose promotion fails (#98, tick), and a response refused as not append-only
  (#100, `respond_to_review` -> `ralph_failure.record_attempt`) each spend an Attempt. A
  session limit before the Story branch exists writes a comment-only Handoff (#99); the
  Handoff push names both refs and never uses `-u`. Every one of those paths asks
  `check_breaker` afterwards (`record_failed_attempt`, and a review step that failed): a
  Story blocked there counts toward `limits.circuit_breaker` (world
  `breaker_halts_after_failed_attempts`, PR #101 review).

- Feature completion (#171, `ralph_feature`) finds an existing open PR by both
  head and base before creating one. After publishing, it compares the PR head
  with the named local Feature ref, requires every `gating[].name` context of the
  Feature head's config (next bullet) and `ralph/model-review` to explicitly succeed, and pins `gh pr merge --rebase`
  with `--match-head-commit`. Missing/pending checks return a successful pending
  result before PRD close or cleanup; a later Tick reuses the PR. Failing checks
  name the contexts and PR URL on the PRD and add only `ready-for-human`. No
  Feature-level Review Agent or synthetic approval is launched by this pass.

- **The rebased Feature head's `.ralph.yml` governs its gating and required checks**
  (#190), never the base's, which is what the Slot has checked out when the Tick starts.
  The plan is built before that head exists, so its `config` step (between `rebase` and
  `gating`) reads it at run time: `head_config` validates the *committed* file
  (`git show refs/heads/<feature>:.ralph.yml`, not the worktree's). `.ralph.yml` is a
  protected path, so the Feature's changes to it were human-approved on Story PRs. Missing or
  invalid blocks the Feature at `config`, with every field path on the PRD; there is no
  fallback. Only `branching` comes from the Tick's config. A `runs: github` step of that
  config (#216) is not run by the pass, but its check is required like every other. GOTCHA: a mock `git` that drives
  a completion pass must answer that `git show`.

- **A stopped Feature completion says why** (#191): `run_feature_plan` returns a `Failure`
  (what failed, plus its output's last `TAIL_LINES` lines, at most `TAIL_CHARS`
  characters, control characters stripped). The CLI prints it under `BLOCKED:` for every
  step that has one; only the `rebase` and `gating` blockers also put it on the PRD, via
  `{failure}` in their `on_fail` comment. A failed `sync` stays off the PRD. The fence is
  longer than any backtick run in the tail, and placeholders are filled in one pass, so
  output is never read as Markdown or as a placeholder. Gating output is decoded with
  `errors="replace"`: a step printing non-UTF-8 bytes used to crash the pass.

- **A Feature branch another worktree holds is skipped** (#192, the Feature's #142): the CLI
  asks `branch_worktree` (`git worktree list --porcelain -z`) before running the plan, and a
  holder other than its own checkout gets one `SKIPPED:` line naming PRD, branch and path,
  and exit 0. No fetch, comment or label; the PRD stays `state:ready`, so a later Tick
  integrates it. GOTCHA: a worktree in the middle of a rebase is listed as detached, so that
  hold still fails at `sync`, off the PRD, with git's own message.

- Feature PRs **inherit** their Stories' model reviews (#172, ADR-0010; this replaces
  #171's F-1 "missing review" triage). After the failing-check verdict and before
  the merge, `_checked_feature_pr` calls `gather_inheritance` (merged, Ralph-managed
  Story PRs via `gh pr list --state merged --base <feature>`, each one's
  `gh pr diff` patch-id, and `feature_commits` = `origin/<base>..refs/heads/<feature>`
  patch-ids), then the pure `inheritance_verdict`. If it holds and `ralph/model-review` is
  still pending or absent, the pass writes the context itself (`inheritance_status`)
  on exactly the gated head, naming the source Story PRs. If it fails, the PRD gets a
  comment listing `story/#N` and `commit/<sha7> "subject"` and is labelled
  `ready-for-human` (no breaker). GOTCHAS: (1) the plan step's `stories` comes from
  `feature_stories(prd, backlog)`, and `None` (unread backlog) refuses. (2) A Story PR
  is matched as **one** patch (its whole diff), so a rebase-merged multi-commit Story
  fails closed. (3) Tick harnesses that drive a Feature to merge must answer
  `gh pr list --state merged` with a reviewed managed PR per Story
  (`TickHarness.set_merged_story_pull_requests`, the scenario `seed_reviewed_story`). (4) Story comments are read through `ralph_review_round.story_comments`, which
  raises `RuntimeError` (not `CalledProcessError`) on a `gh` failure; `gather_inheritance`
  turns that into a named `story/#N` refusal so the Feature takes the blocker path (F-1).

- **A Story completes only on a head that contains its base** (#168, ADR-0011). The check and
  the merge that repairs it belong to the review window (`review.md`), just before
  `ralph_review_complete.complete`; `complete` itself does not check again, and neither does
  `--complete-story` by hand. The gap between check and merge is left to branch protection's
  "Require branches to be up to date before merging". A Feature's inheritance needs nothing
  extra: the updated head carries `ralph/model-review`, or an approval that `approval_for`
  resolves through the base-update record. A head that resolved a conflict (#219) inherits
  neither: it needs its own review, and its own human approval if a protected path conflicted.
- **Agent Bench Verification** (#185, ADR-0012) is `lib/ralph_bench.py` (`ralph --bench-story`).
  The seams are pure: `procedure`/`step_count` read the Story body outside code fences,
  `validate_report` accepts a `ralph-bench/v1` report whole or refuses it, and `bench_anchor`/
  `latest_report` read records back from trusted commenters only. The report is posted before it
  is acted on, and `finish` completes a recorded `pass` for the current anchor without a new bench
  run. An Orphan Story is merged in `_orphan_merge` before it is closed, only at the anchor.
  GOTCHA: a report comment quotes raw bench output, which may hold a `json` fence of its own, so
  the record is the *last* fence of the comment, never the first.
  GOTCHA: `step_count` is the only source of the expected steps, never the report itself; 0
  parks the Story. `recorded_reports` holds a record to `validate_report` again before it counts.
  A `continuing` report (#187) needs a `next_check`, in the future only for a *new* report
  (`now` given): a recorded one is read back after its time has passed. `not_due_until` is the one
  place that decides whether a run is due, from the latest report at the current anchor;
  `bench_story` asks again, since another Slot may have recorded the report after selection.
  A record also holds the `procedure_digest` it was run from, so an edited procedure, or a record
  without one, starts a fresh run.
- **Bench outcomes other than `pass`** (#186). `fail` runs `bench_fail_plan` (the
  `ralph-bench-fail:v1` comment, then `state:ready`); `needs-human` parks through
  `ralph_failure.park_plan`. Both quote steps with `steps_with`, inside a fence the evidence
  cannot close, so raw bench output mentions nobody. `recorded_reports` returns the trusted
  comments after the last report too: `acted_on` looks there for the outcome's own comment to
  decide between finishing from the record and a new bench run, and `bench_prompt` shows what
  people wrote.
  A `continuing` report has no outcome comment: only its next check decides.
  GOTCHA: the Implementation Agent sees `state:in-progress`, never `state:ready`, so
  `iterate.v1.md` 2a recognises rework by the comment's marker.
