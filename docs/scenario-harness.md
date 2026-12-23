# The scenario harness

The scenario harness (PRD #85) runs the real Ralph Loop — `ralph --run`, one
**Tick** after another — against a world that keeps state, and checks a fixed
list of loop invariants after every Tick. It exists because the Loop's worst
failures are not a wrong line a unit test would flag but a failure to **make
progress across Ticks**: a round answered seventeen times, an iteration
relaunched forty-one times. Those only show up when the Loop is run repeatedly
against a GitHub that remembers what was written.

**The rule for Loop fixes: reproduce it as a scenario first.** A Loop bug is
committed as a scenario that goes red on the current code, then fixed, and the
same scenario turns green with the fix. The worked example at the end of this
guide is how autopilot_controller Story #64 / PR #94 was fixed that way.

## What a scenario runs against

| Piece | Where | What it is |
|---|---|---|
| Fake GitHub | `test/scenarios/fakes/gh` | A `gh` on PATH backed by one JSON state file: issues, labels, comments, pull requests, reviews, inline threads and replies, statuses, merges. A write is visible to every later read, in the same Tick or the next. |
| Git | a bare remote in a temp directory | Real `git`: pushes, ancestry and branch creation behave as in production. A pull request's `headRefOid` is read from the remote when asked, so a push moves it exactly as on GitHub. |
| Scripted agents | `test/scenarios/fakes/agent` | One executable on PATH as `claude` and as `codex`. It answers in the provider's own transcript and usage shape, behaves as the scenario's profile says, and records the argv and the full prompt it was given. |
| Invariants | `test/scenarios/invariants.py` | Checked after **every** Tick of **every** scenario. |
| Prompt contracts | `test/scenarios/contracts.py` | Required and forbidden instructions per phase, checked against the prompts the agents actually received. |

The fake **fails closed**: any `gh` subcommand, flag, `--json` field or API
route it does not emulate exits non-zero with `unemulated gh call: …`, and the
harness fails the scenario on it even when the Loop swallowed the error. When
the Loop starts using new GitHub surface, extend the fake — do not loosen it.

Run the tier on its own with

```sh
python3 -m unittest discover -s test/scenarios -t test/scenarios
```

or as part of the gate, `test/run.sh`, which runs every tier and refuses to
report green if one could not run.

## Writing a scenario

A scenario is data: one JSON file in `test/scenarios/worlds/`. Adding a file
adds a test; no harness code is needed.

```json
{
  "description": "One AFK Orphan Story goes from state:ready to Passing.",
  "config": { "version": 1, "gating": [{"name": "test", "run": "true"}],
              "notify": {"github": "maintainer"},
              "review": {"wait_minutes": 2, "poll_seconds": 0.05},
              "models": { "...": "a catalog, as in .ralph.yml" } },
  "github": {
    "ci": [{"__typename": "CheckRun", "name": "test", "status": "COMPLETED", "conclusion": "SUCCESS"}],
    "issues": [{"number": 1, "title": "Add the greeting",
                "labels": ["type:afk", "prio:1", "state:ready"],
                "body": "## Acceptance Criteria\n- [ ] the greeting exists\n\nParent: None\nDepends on: None\n"}]
  },
  "agents": {"implementation": "cooperative", "review": "cooperative"},
  "ticks": 3,
  "expect": {"1": "passing"}
}
```

- `config` becomes the world's committed `.ralph.yml`. The review
  window (`wait_minutes: 2`) is an upper bound: a Tick leaves it as soon as the
  negotiation settles. Keep it long enough for a whole negotiation on a loaded
  machine, since a window that closes early leaves the Story open.
- `github.issues` is the starting backlog; the canonical labels are seeded for
  you. `github.ci` is the CI rollup every head reports.
  A head that conflicts with its base reports none, as on GitHub, and a merge is
  refused until the checks have run.
- `github.ci_pending_reads: N` keeps CI running for the first N reads of each new
  head. `github.ci_red_heads: N` makes every check of the first N heads finish
  failing; later heads report `github.ci`. `github.ci_log` is the log every failed
  job has; without it the log cannot be fetched. `github.base_moves` is a list of
  `{path: text}`: at the first read of each new head, the next one lands on the
  pull request's base, so a base can move *because* the Loop waited for CI. `conflict_on_create` is set in the state
  file, not in the world: one `{path: text}` that lands on the base as the pull
  request is created, before CI can start (`test_base_update.py`).
- `agents` names a behaviour profile per **role** (`implementation`, `review`)
  or per **phase** (`iteration`, `review`, `response`, `repair`, `arbitration`,
  `conflict`, `bench`); a phase
  entry wins, so a Story can iterate cooperatively and then answer a review
  badly. `agents.stories` gives one Story its own profiles the same way
  (`{"stories": {"1": {"iteration": "needs-human"}}}`), so a world can mix a
  Story that waits on a human with one that fails.
- `ticks` is the budget; the runner stops early once every Story in `expect`
  has reached its state.
- `expect` maps a Story to `passing`, `blocked`, `needs-human`, `parked`
  (`needs-human` without `state:blocked`: waiting on a human, not the circuit
  breaker's halt) or `awaiting-bench` — or, only when that is the point of the
  scenario, to a
  state that is not finished (`ready`, `in-progress`, `in-review`), which
  exempts that Story from the terminal invariant.
- `tick_exit` is the exit code a Tick is expected to end with (default 0), for
  a scenario whose point is that the Tick refuses.
- `mount_ai_utils: committed | drifted` mounts a copy of the ai-utils under
  test inside the world as a submodule, for the Superproject pointer check.

### Several Slots against one backlog

A world may declare `"slots": ["1", "2", "3"]`. Each is a real worktree of
one checkout, sharing the bare remote and fake GitHub state. Omitting `slots`
keeps the existing single-Slot world and `ticks` behaviour.

`"machines": {"2": "b"}` puts a Slot on **another machine**: its own clone of
the same remote, so it shares the backlog, the refs and the Claims and nothing
else. Omitting `machines` puts every Slot on one machine, as before, and naming
an undeclared Slot is an error. Reach for it when a scenario models a
**takeover**: the Slots of one machine are worktrees of one clone (ADR-0008),
so git refuses the second one a Story branch the first still has checked out.
Releasing a Claim detaches first, which keeps that out of an orderly
hand-over's way — but a takeover is precisely the case where the previous
holder never released and so never detached, and ADR-0008's takeover is
cross-machine by construction ("the next unit may be taken by any Slot on any
machine").

Use `steps` for deterministic interleaving, within the `ticks` budget:

```json
"slots": ["1", "2"],
"ticks": 3,
"steps": [
  {"slot": "1", "action": "tick", "pause": "after-claim"},
  {"slot": "2", "action": "tick"},
  {"slot": "1", "action": "resume"}
]
```

| Step | Behaviour |
|---|---|
| `tick` | Run the named Slot's real Tick to its end. |
| `tick`, `pause: after-claim` | Wait until the scripted Implementation Agent starts with its Story's Claim, then suspend the entire Tick process group before the agent does work. The heartbeat pauses too. |
| `tick`, `pause: issue-view`, `issue: N` | Suspend at the fresh issue read for reconciliation, before the fake takes its state lock. |
| `tick`, `pause: bench-checkout` | Suspend once the Slot, holding the Bench Claim, is detached at the bench anchor and before a Bench Agent is launched (a `post-checkout` hook in its clone). |
| `tick`, `pause: bench-run` | As `after-claim`, when the scripted Bench Agent starts: the Slot holds the Bench Claim and has not touched the bench. |
| `resume` | Release that agent's barrier and continue the paused Tick to its end. |
| `expire` | Replace the paused Slot's Story lease on the real remote with an expired lease of the same holder, by compare-and-swap. `"claim": "bench"` expires its Bench Claim instead. No wall-clock lease wait is needed. |

A step may also carry its own `"agents"`, merged over the world's for that one
Tick (`{"slot": "1", "action": "tick", "agents": {"iteration": "needs-human"}}`).
An agent reads its behaviour from the environment of the Tick that launched it,
so this is how one Slot's agent behaves differently from another's — a Slot
resuming into a Claim another Slot took over has to.

Every step names a declared Slot. A Slot must be paused before `resume` or
`expire`; another `tick` cannot start while it is active. Explicit steps all
run, even if the expectations are reached early. Invariants run after each
step, including pauses and expiry; the final step checks the terminal budget.
Cleanup kills any still-paused process group before deleting the world.

`two_slots_different_stories.json` pauses Slot 1 on an in-progress Story while
Slot 2 skips that Claim and completes a Ready Story. Slot 1 then resumes.
`two_slots_one_feature.json` (#141) pauses Slot 1 on a Feature Story, holding
its PRD's Claim too; Slot 2 skips the sibling and completes the Orphan Story,
and Slot 1 then works both siblings in turn.
`two_slots_one_bench.json` (#188) pauses Slot 1's Bench Agent; Slot 2 implements the
other HIL Story, leaves the bench alone and completes the AFK Story, and Slot 1 then
verifies both.
`lid_close_fences_the_resumed_slot.json` is the takeover: Slot 1 claims and its
machine sleeps, the lease expires, Slot 2 (on machine `b`) takes the Claim over
and is working the Story when Slot 1 wakes, and Slot 1's next mutation is
refused on the Claim it no longer holds.

The call log identifies each Slot. Git remains real: a receive hook on the bare remote
observes accepted pushes, and the GitHub fake observes issue, pull request, review,
reply, comment-edit and status writes. Each write records its issue numbers
and a snapshot of remote Claims at the write. The
`claim-held-for-mutation` invariant checks the holder and expiry at that
instant, including branch deletion and pushes by the scripted agent. A later
Claim release or takeover cannot hide an earlier violation. Claim-ref pushes
are coordination operations, and harness setup/control operations outside a
Slot are excluded. This invariant observes writes; it does not enforce the
product's mutation fencing (#139, `docs/agents/tick.md`), which refuses a
fenced subcommand with exit 21 — the invariant is what catches a write the
fence let through.

### The profile matrix

A world's `matrix` runs it again with one profile swapped in, once per pair,
each with its own expected state:

```json
"matrix": {
  "response": {
    "literal-noop": {"expect": {"1": "needs-human"},
                     "why": "No commit and every Finding unresolved is not an answer."}
  }
}
```

## Agent profiles

Each profile is a behaviour per phase in `PROFILES` in `fakes/agent`:

| Profile | Behaviour |
|---|---|
| `cooperative` | Commits and pushes the Story's work and signals done; reviews approve; answers a review by appending a fix commit and accepting every Finding; resolves a conflict with the base by keeping both sides; repairs a red check with a commit; passes every step of a Bench Test Procedure, at the commit it finds checked out. Without a `bench` entry in `agents`, a Bench Agent is cooperative. |
| `bench-soak` | Bench only: reports `continuing` with a next check in a week, then passes once its prompt holds that report. |
| `strict-once` / `strict` | Review only: request changes in round one then approve / request changes every round. The Finding anchors on the diff the reviewer was actually given. |
| `dispute-all` | Answers a review by changing nothing and disputing every Finding, with evidence. |
| `literal-noop` | Follows the most restrictive instruction it was given and changes nothing: no commit, every Finding `unresolved`, a review with no findings, a repair that blames the runner. |
| `criteria-mapping` | Iteration and response only: the cooperative work plus a Criteria Mapping, which the fix changes. |
| `needs-human` | Iteration only: says what a human must do and ends with the `RALPH-NEEDS-HUMAN:` signal, changing nothing. |
| `edit-shared` | Iteration only: the cooperative work plus a change to line 6 of the world's `shared.txt`, so a base that changes a nearby line merges cleanly and still changes the Story's patch. |
| `conflict-follow-up` / `conflict-unrelated` / `conflict-stop` / `conflict-push` | Conflict only: resolve it and add a separate commit / also edit a path that did not conflict in the merge commit, which Ralph must refuse / stop as unsure / resolve it, try to push that itself, and stop. |
| `evidence` | Iteration only: the cooperative work plus an image and a text file under the Evidence folder. Asks a human to attach them, as golf_practice #45 did, when its prompt names no Evidence folder. |
| `idle-handoff` | Iteration only: writes another Handoff through `ralph --checkpoint` and changes nothing else, as autopilot_controller #162 did over a bench measurement. |
| `bench-fails-first` | Bench only: the last step fails until a second iteration has worked on the Story. |
| `bench-needs-person` | Bench only: the last step needs a person, until the prompt holds an earlier Bench Report. |
| `empty-usage` | Exits cleanly with no output and zero tokens. |
| `invalid-output` | Malformed contract JSON; an iteration that signals done without doing the work. |
| `session-limit` | The provider's own session-limit line, exit 1, no transcript. |
| `commit-no-push` / `amend-history` | Git misbehaviour: commits without pushing / rewrites the branch. A Review Agent cannot commit, so under these it reviews cooperatively. |
| `slot-fix` / `slot-rewrite` | Response and arbitration only: append a fix / rewrite the reviewed commit in the current checkout, without selecting a branch. Exposes agents launched in a detached Slot. |

To add a profile, write a function per phase that takes the run's context
(`prompt`, `model`, `story`, `head`, `round`, `provider`) and returns the
agent's words, `(words, usage)`, or `Raw(text, rc)` for output that is not a
transcript at all, and register it in `PROFILES`. A responder self-reports a
wrong model on purpose: what an agent says it is, is not evidence of what ran.

## Loop invariants

After every Tick the runner evaluates each of these against the fake's state,
the call log and the remote. A violation stops the scenario and reports the
Tick, the invariant, the records involved and the last calls.

| Invariant | Holds when |
|---|---|
| `one-result-per-round` | At most one Review Agent result per (head, Negotiation Round). |
| `one-response-per-round` | At most one Implementation Agent response per (head, Negotiation Round), wherever it was recorded. |
| `invocation-limit` | Model invocations per Story stay within `limits.max_attempts + 2 × review.max_rounds`, read from the world's config, plus `2 × review.max_rounds` per distinct human arbitration recorded on the Story, plus 3 for each distinct pair of conflicting commits: the attempt, and the review and response its resolution may add. |
| `one-attempt-per-conflict` | The Implementation Agent is launched at most once per Story on the same (head, base) conflict. |
| `branch-only-grows` | Every branch head descends from the head it had after the previous Tick. |
| `empty-runs-never-count` | A run with no output or zero usage never backs a recorded result, a recorded response or a promotion into review. |
| `prompt-contract` | Every prompt an agent received carries its phase's required instructions and none of its forbidden ones. |
| `claim-held-for-mutation` | Every successful issue-related push or GitHub write by a Slot has that Slot’s unexpired Claim at write time; failures name the Slot and issue. The one exemption is the **token ledger** (read through `ralph_ledger.LEDGER_MARKER`): it is written *after* the invocation it accounts for, so no Claim can cover it and no dispatcher fence can reach it, and a Slot whose lease lapsed mid-invocation still spent those tokens. It gates nothing and moves no state; the alternative is losing the row. |
| `one-bench-agent` | No two Bench Agent runs overlap in time, whichever Slots launched them. |
| `terminal-within-budget` | By the last Tick every Story is Passing, `state:blocked`, `needs-human` or `state:awaiting-bench`. |

Records are always read with the Loop's own parsers (`ralph_review`), never by
re-implementing its markers in the harness. Records a world *starts* with — a
capture's production history — are the baseline and never count against the
scenario.

To add an invariant, write a function from an `Observation` to a list of
`Violation`s, add it to `INVARIANTS`, and add a **hand-built world that
violates it** to `test/scenarios/test_invariants.py`. An invariant that has
never been seen red proves nothing.

## Capturing a production incident

```sh
cd <target repository>
ralph --capture 64 --out /tmp/capture --redact
```

`ralph --capture STORY` reads, through the real `gh` and with reads only, the
Story (labels, comments), its PRD, its newest Ralph-managed Story Pull Request
(comments, reviews, inline threads, check rollup), and the pull request's
commit chain, and writes them in the fake's state format. No git content is
captured: a world rebuilds a synthetic commit chain of the same shape and
translates every captured commit id to its replay counterpart.

`--redact` makes a capture of a private repository safe to commit to a public
one. It is a whitelist: Ralph's own `<!-- ralph… -->` markers, the named
structural fields of each fenced record, the Finding headings and the generated
header lines survive; every other line, HTML comment, table and JSON string —
however short — becomes `[redacted]`. The Token Ledger is regenerated from its
redacted payload rather than copied, titles become `Story N` / `PRD N`, branches are renamed to what the
Loop derives from those titles, and file paths are mapped consistently. Read
the output before committing it.

A world loads a capture with

```json
"github": {
  "capture": "captures/autopilot-controller-64.json",
  "rewind_to": "2026-09-23T08:18:36Z",
  "labels": {"64": ["prio:5", "type:afk", "state:in-review",
                    "model:impl:gpt-5.6-sol", "model:review:claude-opus-5"]}
}
```

A capture is the Story as it is *now*; `rewind_to` replays it from the moment
the incident started, dropping every comment, review, thread item and status
recorded later, dropping a pull request opened later and reopening one merged
later. `labels` restores the labels as they were then.

## Committing red: `known_defect`

A scenario — or one matrix pair — that fails on the current code is committed
with the open issue that will fix it:

```json
"known_defect": {"story": "#91", "invariant": "one-response-per-round",
                 "why": "The response record is posted to the pull request, but needs_review() counts answers on the Story."}
```

The test then **requires** it to fail on that invariant (or on a `failure`
substring, for a Tick that fails outright), and fails loudly the moment it
passes: the Story that fixes it must remove the declaration in the same
change.

## Worked example: autopilot_controller #64 / PR #94

In production, after one round-one review requested changes, the
Implementation Agent answered the same head seventeen times.

1. **Capture.** `ralph --capture 64 --redact` in the target repository; the
   file went to `worlds/captures/autopilot-controller-64.json`.
2. **Replay, red.** `replay_64_dispute.json` loads it, rewinds to the moment the
   round-one result was recorded, and runs a responder that changes nothing and
   disputes every Finding — as codex effectively did. On the unfixed code:

   ```
   tick 1: invariant one-response-per-round violated: #64 head b709bcd round 1 answered 7 times; limit 1
   ```

   It was committed with `known_defect` naming #91.
3. **Root cause from the trace.** The call log showed each answer posted with
   `gh pr comment`, while every reader of the negotiation state reads the
   Story's comments. The round never read as answered, so each poll launched
   the responder again. A cooperative responder had masked it for months:
   its fix commit made a new head that was simply unreviewed.
4. **Fix, green.** The record moved to the Story (#91). The replay then ended
   in a bounded number of rounds, escalated, with every invariant holding, and
   its `known_defect` came off in the same commit.
5. **What else it caught.** Adding the `prompt-contract` invariant turned every
   negotiation scenario red on the second half of that incident: the reviewer's
   read-only line reached the responder (#92).
