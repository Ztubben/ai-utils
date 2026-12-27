# ai-utils

Reusable, project-agnostic tooling shared across embedded projects as a git submodule. Hosts the Ralph Loop machinery and supporting skills. Contains no project-specific source, issues, or CI.

## Language

**Target Repository**:
The repository whose backlog Ralph works and whose code Ralph modifies. It owns everything project-specific: the committed `.ralph.yml`, the gating steps, CI, credentials, model profiles, protected control-plane policy, and the notify handle. Usually the target repository is the superproject that mounts `ai-utils` as a submodule, in which case Ralph never mutates the mounted `ai-utils` checkout. When `ai-utils` is itself the checkout root it is its own target repository and Ralph works its backlog directly; its target-repository configuration is an instance of the shipped contracts, never a default inherited by embedding repositories (ADR-0001 amendment).
_Avoid_: host repo, project repo, consuming repo (use "target repository")

**Superproject**:
The parent embedded project that mounts `ai-utils` as a submodule — the target repository of that mount. Ralph runs against it and, in this arrangement, never modifies the mounted `ai-utils` checkout.
_Avoid_: parent repo, host project (use "superproject")

**Ralph Loop**:
The autonomous coding agent loop that scans the superproject's backlog for workable stories and implements them test-first. Shipped from `ai-utils`, executed from the superproject root. Ralph integrates into the configured base branch (default `main`), and never commits on `main` itself; any promotion beyond that base, including slower-cadence integration/regression bench testing, is human-owned and outside Ralph's scope.
_Avoid_: the agent, the bot, the runner (use "Ralph Loop" or "Ralph")

**Story**:
A single unit of backlog work, tracked as a GitHub Issue on the superproject. Every story is classified as either an AFK Story or a HIL Story, and is either part of a Feature (its parent is that Feature's PRD) or an Orphan Story.
_Avoid_: task, ticket, card (use "story")

**PRD**:
A Product Requirements Document, tracked as a GitHub Issue on the superproject. Each PRD describes exactly one Feature and is the parent issue of that Feature's stories. A PRD is not a story: it carries the `prd` label, is exempt from story-shape rules, and is never selected for implementation. Its Feature may count as complete only once the PRD carries `state:ready` (story breakdown finished) and all of its stories are Passing. The PRD issue is closed when its Feature merges into the base branch — a closed PRD means the Feature's code is in the base branch.

**Feature**:
The unit of work described by one PRD: the set of stories whose parent is that PRD issue. A Feature is complete only when all of its stories are Passing. Story-level dependencies never cross a Feature boundary: a Feature story may depend only on same-Feature stories, Orphan Stories, or PRDs; cross-Feature ordering is expressed as a dependency between PRD issues, and every Feature story inherits its PRD's unsatisfied dependencies. An Orphan Story may not depend on a Feature story.
_Avoid_: epic, milestone (use "feature")

**Orphan Story**:
A story with no parent PRD — it belongs to no Feature (e.g. a standalone bugfix or chore). Orphan stories are worked on their own story branch and integrate directly into the base branch when Passing. Every story works on its own story branch; what distinguishes an Orphan Story is only that its pull request targets the base branch rather than a Feature Branch.

**Feature Branch**:
The integration branch for one Feature, created from the base branch when the Feature's first story opens its pull request, and named after the PRD issue. Each of the Feature's stories works on its own story branch cut from the current feature-branch tip and merges into the feature branch through its own pull request; the feature branch merges into the base branch only when the Feature is complete. Invariant: a feature branch contains only reviewed, merged story work — no story's work in progress ever reaches it.

**Story Pull Request**:
The one Ralph-managed pull request a story owns, from its story branch into its base — the base branch for an Orphan Story, its Feature Branch for a Feature story. The story is the unit of the pull request, so the reviewed diff is that story's change alone and the Negotiation Round budget is that story's own. A Feature's stories never share one.

**Evidence**:
Files that show a human what a story did — screenshots, captured output, measurement logs — committed to the story's own branch. An acceptance criterion that asks for evidence is met once the files are committed, before any pull request exists; the orchestrator then shows them on the Story Pull Request, images inline and other files linked, pinned to the head commit.
_Avoid_: attachments, artifacts (use "Evidence")

**Evidence folder**:
Where one story's Evidence is committed: the `evidence.folder` pattern in `.ralph.yml`, default `docs/evidence/{issue}/`. One folder per story, inside the superproject. Missing or empty means the Story Pull Request has no Evidence section.

**Criteria Mapping**:
Which check exercises each acceptance criterion of one story: a verification command, a CI check, committed Evidence or, for a HIL story's bench-only criterion, the Bench Test Procedure, shown as pending bench verification. The Implementation Agent commits it as `criteria.yml` in the Evidence folder; the Story Pull Request and the review bundle show it as of the head under review. It guides the reviewer and makes gaps visible, and gates nothing: CI and the bench decide what has passed.
_Avoid_: traceability matrix, coverage report

**Replay**:
An opt-in measurement an operator starts by hand (`ralph --replay`): historical stories are worked or reviewed again, in throwaway checkouts, with the Model Profiles the operator names, so that model pairings can be compared. It publishes nothing, assigns no story and never runs a tick.
_Avoid_: benchmark run, eval

**Replay Case**:
One historical story pinned for a Replay: its text, the commit it starts from, the checks that score a result independently, and the confirmed findings a reviewer of its historical patch should have raised. Lives in `replay/cases/`.

**Reset-on-block**:
When a Feature's story is demoted to `state:blocked`, its work stays where it already is — on its own story branch, which never reached the feature branch — and that branch is pushed so a human can reach it. The demotion comment on the issue must describe the failure and name the branch. Nothing is rewound and no sibling story is disturbed.

**AFK Story** (Away-From-Keyboard):
A story whose acceptance criteria are fully verifiable by CI alone, with no hardware in the loop (e.g. pure-software logic, parsing, refactors, build config). It is Passing as soon as CI is green; Ralph may immediately continue to the next story.

**HIL Story** (Human-In-the-Loop):
A story whose acceptance criteria require verification on the physical bench (e.g. GPIO, timing, sensors, actuators — anything whose real behavior CI cannot observe). After Ralph implements it and CI is green, it enters Awaiting Bench Verification and is not Passing until it is bench-verified: by the human, or by a Bench Agent where the project opts in (see **Agent Bench Verification**). There are exactly two runtime story types (AFK, HIL); a story needing a human *design decision before coding* is not a third type — it is a Blocker (kept out of `state:ready`, e.g. `ready-for-human`) until the human resolves it.
_Avoid_: HITL (use "HIL")

**Bench-testable**:
A property of a HIL story: its acceptance criteria can be verified on the physical hardware bench, one story in isolation, without depending on other unverified work. Within a Feature, this isolation is commit-anchored: each HIL story is verified at its recorded completion commit, in commit order — never at the moving feature-branch tip.

**Independently verifiable**:
A required property of every story: the code it adds must be reachable and exercised, never orphaned. Implementing a function or class that nothing calls is disallowed, because unexercised code cannot be verified (by CI for AFK stories, or on the bench for HIL stories). Each story is a vertical slice that produces observable behavior.
_Avoid_: vertical slice, tracer bullet (use "independently verifiable")

**Gating steps**:
The project-specific set of quality checks Ralph must run and pass before a story counts (e.g. build, unit tests, lint). Declared by each superproject, run **locally** by Ralph (a local mirror of CI, kept low-verbosity to save cost and context), and configurable — the superproject decides which steps Ralph runs. A step may instead be **deferred** (`runs: github`): Ralph never runs it, and no review round starts on a pull-request head until the step's check has passed there.

**Awaiting Bench Verification**:
The state a HIL story enters after Ralph has implemented it and CI is green, but before the behavior has been confirmed on the bench. On entering this state the story records its completion commit (the **bench anchor**), and the human or the Bench Agent verifies at that commit. Ralph may keep implementing other stories that are **not blocked by** a story in this state — including siblings of the same Feature, which build on its merged code — but it must not start a story that depends on one. A Feature is refused integration into the base branch while any of its HIL stories is still unverified, so unverified hardware code reaches the Feature Branch and never the base branch.

**Agent Bench Verification**:
Bench verification of a HIL story by a Bench Agent instead of a human, on hardware reachable from the Loop's machine. A project opts in with `bench.verifier: agent` in `.ralph.yml`; the default is `human`. A Tick then takes a story Awaiting Bench Verification as a `bench #N` action, and a `pass` closes it as Passing. A `fail` sends it back to `state:ready` for rework with a bench-fail comment naming the failed steps, and a `needs-human` parks it on **needs-human**, still Awaiting Bench Verification, listing only the steps that physically require a person. A procedure longer than one run, such as a week's soak test, continues across Ticks: the story keeps its state and is skipped until the next check its last Bench Report asked for.

**Bench Agent**:
The fresh-context agent that runs one HIL story's Bench Test Procedure on the real hardware, detached at the story's bench anchor. It is run by the story's assigned review model, so the implementer never verifies its own work. It verifies and never fixes, and it holds no GitHub credential: Ralph publishes its Bench Report.
_Avoid_: test agent, HIL agent

**Bench Report**:
What a Bench Agent returns (`ralph-bench/v1`): the bench anchor, a verdict (`pass`, `fail`, `needs-human`, or `continuing` with the time of the next check), and a result with evidence for every step of the procedure. Ralph validates it and posts it on the story before acting on it. A missing or invalid report is an infrastructure failure that a later Tick retries, never a verdict and never an Attempt.

**Passing** (a.k.a. **Done**):
For an AFK story: CI is green. For a HIL story: CI is green **and** it has been bench-verified, by the human or, in a project with `bench.verifier: agent`, by a Bench Agent whose valid Bench Report says `pass`. CI being green is never sufficient to mark a HIL story Passing.
_Avoid_: complete, finished, closed (use "passing" / "Done")

**Tick**:
One scheduled run of the Ralph Loop, triggered every 5 hours by the local scheduler and bounded by the Claude session window. A tick first resumes active work — a Story in `state:in-progress` from an implementation checkpoint or in `state:in-review` during model-review negotiation — before scanning for new `state:ready` work, then works as many eligible stories as the session budget allows. Every tick runs in a Slot, and only one tick per Slot runs at a time; an overlapping tick in the same Slot exits immediately. Ticks in different Slots, on one machine or several, run concurrently and never work the same issue at once, because each holds the issue's Claim. The target repository sets how many Slots a machine may run; by default it is one, which keeps the loop single-threaded. When the session limit is reached the current iteration checkpoints (Handoff) and the tick ends cleanly.
_Avoid_: run, cron run (use "tick")

**Slot**:
A working copy of the target repository dedicated to one Ralph Loop: a worktree that shares the repository's history and branches but has its own files on disk. A Loop runs only in its Slot, a Slot is reused tick after tick, and the number of Slots caps how many Loops run at once. The operator's own checkout is never a Slot, so a human can work there, for example authoring stories, while Loops run.
_Avoid_: runner, workspace, sandbox (use "Slot")

**Claim**:
A Slot's exclusive, time-limited hold on one issue — a Story or a PRD — held on the shared remote so it is honoured by Slots on every machine. Ralph changes an issue, or the branches and pull requests that belong to it, only while holding its Claim: a Story's Claim covers working it and acting on a human's review of it, a PRD's Claim covers integrating its Feature and, unless the target repository lifts it, every unit of work on one of the Feature's Stories, so one Slot at a time works a Feature. A Claim lasts one unit of work (an Iteration, a Negotiation Round, one bounded wait on review, one Feature integration) and is released when it ends, so the next time the Story is selected any Slot on any machine may claim it and resume from its Handoff. A Claim that is not renewed before it expires may be taken over by another Slot. A Claim is runtime coordination, not backlog state: it never changes a Story's labels. One Claim is not on an issue: the **Bench Claim**.
_Avoid_: lock, reservation, assignment (use "Claim"; "assignment" means the Story's Model Profiles)

**Bench Claim**:
The one project-wide Claim on the physical bench, so that only one Bench Agent at a time drives it. A Slot takes it, beside the story's own Claim, before it launches a Bench Agent and releases it when the run ends, whatever the outcome. While another Slot holds it, a Tick skips bench work and goes on with the rest of the backlog. It is renewed, expires and is recovered like any Claim; a run that lost it records no verdict. It does not cover a human working at the bench.
_Avoid_: bench lock, bench reservation (use "Bench Claim")

**Tooling Commit**:
The commit of `ai-utils` a tick runs, decided once when the tick starts and never changed while it runs. In a Superproject it is the commit the superproject pins; when `ai-utils` is its own target repository it is the base branch as of tick start. A tick and every agent it launches run the tooling from a frozen copy of this commit, never from a checkout that work is happening in.
_Avoid_: tooling version, ralph version (use "Tooling Commit")

**Last-Known-Good**:
The most recent Tooling Commit that passed a tick's preflight when `ai-utils` is its own target repository. A tick whose new Tooling Commit fails preflight runs the Last-Known-Good one instead and tells a human, until the base branch passes again. A Superproject has no Last-Known-Good: a pinned commit that fails is refused.

**Iteration**:
A single fresh-context agent process within a tick. Ralph **never compacts context**: when context fills, the current iteration terminates after writing a Handoff, and the next iteration resumes the same story with clean context. Stories must be sized to fit within a single context window.
_Avoid_: pass, loop, session (use "iteration")

**Handoff**:
The summary an iteration leaves for the next so a story can resume with clean context: what was done, and the code implemented so far. Stored in the superproject only — the summary as an issue comment (story in `state:in-progress`), the code as WIP commits on the story's own working branch (`ralph/<issue#>-slug`, whichever kind of story it is), never on `main`. A context-full termination that produces a Handoff is a normal checkpoint, not a failed Attempt.

**Learnings**:
Durable, reusable knowledge (conventions, gotchas, HAL patterns) Ralph records in nested `AGENTS.md` files in the superproject, read at story start and updated on genuine discoveries. Global across all features. Distinct from a Handoff, which is transient per-story resume state. At story completion Ralph promotes reusable knowledge to `AGENTS.md` and leaves story-specific notes on the issue. There is no `progress.txt`.
_Avoid_: progress log, patterns file (use "learnings" / "AGENTS.md")

**Model Profile**:
An allowlisted entry in the target repository's model catalog: a stable profile key, the provider adapter that runs it, and the exact configured model identifier. Roles are selected by profile key; the exact model identity is what gets persisted on the story. Replacing a story's recorded assignment is a **human-only** action that rewrites the durable labels and records an audit comment naming the previous identity, the new one, and the reason — Ralph never substitutes a model on its own, because a provider outage is something to retry and resume, not a reason to change who is judging the work.

**Alternation**:
Treating the two selected Model Profiles as a *pair* and swapping which one implements and which one reviews. The resolved role order (the committed defaults, or the operator's `--implementation` / `--review` order) is the first newly assigned story's order; each later newly assigned story swaps the pair, so authorship and review influence stay balanced over the backlog. Alternation advances **only** when a story carrying no assignment starts — a resume, a retried Attempt, and a further Negotiation Round all read their roles off the story's own labels, so no story ever swaps models midway. The alternation phase is loop-local state under the target repository's git dir (next to the tick lock), and `models.alternate: false` keeps the roles fixed.
_Avoid_: rotation, round-robin (use "alternation")

**Implementation Agent**:
The provider-neutral role that implements a story — a fresh-context model process behind one adapter contract, whichever provider backs the assigned Model Profile. It is the only role permitted to edit, commit, and push, and it does so through Ralph's controlled workflow.
_Avoid_: the coder, the implementer (use "Implementation Agent")

**Review Agent**:
The provider-neutral role that independently reviews a story implemented by the other model. It gets a fresh context for every Negotiation Round, is read-only, and holds no GitHub credential — a trusted Ralph-side wrapper validates its structured output and renders it as an ordinary GitHub review.
_Avoid_: the reviewer model, the critic (use "Review Agent")

**In Review**:
The state a story occupies from a locally green implementation until model review is resolved: the marked pull request exists and Ralph is waiting on the Review Agent, on fixes, on disputes, or on human adjudication. A story stays In Review across every Negotiation Round; deadlock blocks that story alone.

**Finding**:
One reviewer objection, carrying a stable identifier, a blocking classification, a source location where applicable, the claim, its evidence, and the governing requirement. A Finding is blocking only for an acceptance-criteria violation, a demonstrable defect, a safety regression, an explicit-rule violation, materially missing tests, or risky scope creep — preferences and unrelated pre-existing issues are explicitly non-blocking. The Implementation Agent answers each Finding by accepting it (an append-only fix commit) or disputing it with evidence.

**Negotiation Round**:
One review-and-respond cycle against an immutable pull-request head: a fresh Review Agent reviews, the Implementation Agent responds, and a fresh Review Agent adjudicates the new head. Round one is a full in-scope review; later rounds adjudicate open Findings and may raise a new blocker only for a fix-induced regression or a serious missed correctness/safety defect. Infrastructure failures and invalid provider output never consume a round. The limit counts reviews, and the last one is not answered, so the default of 3 gives the Implementation Agent two responses. It bounds one disagreement: only reviews recorded since the Story's latest Human Arbitration (either decision) or approving review count, so the fix a human asks for gets a full budget of model review instead of escalating again unreviewed. Earlier rounds stay on record and keep their numbers. Two models that keep disagreeing never restart the count. Exhausting the round limit moves that story to `state:blocked` and requests native human review.

**Human Arbitration**:
The human settling a Story through GitHub's own review controls — there are no commands to learn. An **Approve** is authoritative: it releases the model-review gate on the commit it approved, even while model Findings remain unresolved, clears any escalation, and is recorded on the Story naming the reviewer and the Findings it overrode. A **Request changes** is authoritative feedback: the Story returns to In Review and the assigned Implementation Agent is launched with the human's own words, appending its work like any fix round. An ordinary comment enriches the review context and changes no label, check, or state. Each native review is acted on exactly once. A model never holds authority over a human decision.

One deployment shape closes those controls: GitHub offers neither Approve nor Request changes to the *author* of a pull request, and where Ralph has no identity of its own it opens every pull request as the operator's own account — so the only human in the loop cannot use them, and a Control Plane hold waits forever. There, and only there, an **Approval Marker** stands in: `/approve` or `/request-changes` alone on a line of a pull-request comment, honoured solely from the configured `notify.github` handle, carries exactly the authority the native control would have and is recorded the same way. It is not a command language and adds no authority — it restores one control to the one person who already had it. Giving Ralph its own identity removes the need for it, which is the better fix wherever it is available.
_Avoid_: manual override, human approval command (use "Human Arbitration"); approval bot (use "Approval Marker")

**Control Plane**:
The parts of the target repository that govern Ralph's own review gate — review workflows, prompts, schemas, configuration, and override policy. Each target repository declares its control-plane categories or path patterns; a story touching them always requires native human approval and is never auto-merged, even when it began as an AFK Story.

**Token Ledger**:
The durable per-story record of provider-reported token usage: one versioned machine-readable event per Implementation Agent or Review Agent invocation (role, phase, model, provider, round, head, run identity), kept as a single machine-managed issue comment with a readable table. Telemetry only — it gates nothing, and no invocation is blocked or altered by what it records. The counts come from the provider's own machine-readable output, normalized into five neutral categories — input, cached input, reasoning, output, total. Categories a provider does not expose are recorded as unavailable rather than estimated, and an invocation that produced nothing publishable is recorded all the same: the tokens were still spent.

**needs-human**:
The label that says a story is waiting on a human. Ralph applies it, with a comment tagging the user that says what they must do, in four cases. (1) An iteration ends with the needs-human signal because it can go on only once a human acts: a decision, a restated acceptance criterion, a bench run; or a Bench Report says that steps need a person at the hardware. Only that story is parked. It keeps its state label, spends no Attempt, is never `state:blocked`, and never counts toward the circuit breaker; selection skips it and works the rest of the backlog until the human removes the label, which resumes it where it stopped. (2) An In Review story conflicts with its base and the conflict was not resolved; it is parked the same way. (3) A CI check failed on a story In Review and its repair published no fix, for example because the runner itself failed. That story is parked as in (1), but the failed head has spent its Attempt. (4) The circuit breaker trips, and Ralph applies it to a `state:blocked` story. `needs-human` on a blocked story is the breaker's mark and halts the whole loop until the user resets. The split is deliberate: `needs-human` means waiting on a human, `state:blocked` means Ralph tried and failed.

**Attempt**:
An iteration that ends **without the story reaching green** (gating steps failed, or Ralph is stuck). A context-full checkpoint is not an Attempt, and neither is an iteration that ends with the needs-human signal: waiting on a human is not failing (see **needs-human**). The Implementation Agent's one try at resolving a conflict between an In Review story and its base is not an Attempt either, whatever comes of it: without a resolution the story is parked on **needs-human**. A pull request head whose CI finished red does spend exactly one Attempt, when the Implementation Agent is launched to repair it, and no Negotiation Round. After a configurable number of failed Attempts (default 3), the story moves to `state:blocked`.

**Blocker**:
A condition that makes a story ineligible for Ralph to pick up: an open dependency on a story that is not yet Passing (for a HIL dependency that means bench-verified, not merely CI-green), a missing design decision, or an explicit block label. Ralph only works Ready stories with no open blockers. A story that turns out to need a human only once work has started is not reclassified as a Blocker: it is parked on **needs-human**, and `state:blocked` stays reserved for stories Ralph tried and failed.
