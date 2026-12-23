# A Bench Agent may verify HIL Stories

A HIL Story was Passing only once a human had bench-verified it. Many benches are reachable from the machine the Loop runs on (a serial port, a debug probe, a board on SSH), and there the person only typed the commands of the Bench Test Procedure and closed the issue. Meanwhile every Story that depended on it waited.

**This amends the definition of Passing for HIL Stories.** A HIL Story is Passing when CI is green **and** it has been bench-verified: by a human or, in a project that opts in, by a Bench Agent whose valid Bench Report says `pass`. Green CI and model review alone are still never enough.

## Decisions

- **Opt-in per project.** `bench.verifier` in `.ralph.yml` is `human` (default) or `agent`. With `human` nothing changes. The Tick reads it from the base branch, so an unapproved Story branch cannot turn it on.
- **The bench is described outside the repository.** `bench.instructions` names an optional file on the Loop's machine: how to reach the bench and what never to do there. It may be untracked, so addresses and secrets need not be committed. Its limits override the procedure.
- **A new role, run by the Story's assigned review model.** The implementer never verifies its own work. The Bench Agent has a fresh context and its own prompt (`prompts/bench.v1.md`). It can run commands, because it drives hardware, but it holds no GitHub credential: Ralph validates its report and publishes it.
- **It verifies the bench anchor.** The Slot is detached at the exact commit recorded when the Story entered Awaiting Bench Verification, never at a branch tip.
- **`bench #N` comes after any resume and before any start.** Finishing started work comes first, and a verified Story may unblock ready ones. A Story is run at most once per Tick.
- **One Bench Agent at a time, by the Bench Claim** (#188). A Tick takes the project-wide Bench Claim (ADR-0008) before launching a Bench Agent and releases it when the run ends, whatever the outcome. While another Slot holds it, selection returns no `bench #N` and the Tick works the rest of the backlog. The Claim is verified again immediately before the launch, and a Tick that lost it launches nothing. A run whose Bench Claim was taken over may have shared the bench, so its report is discarded like an invalid one.
- **The Bench Report is a contract, `ralph-bench/v1`.** It names the anchor and a verdict, and holds one entry per procedure step with a result and its evidence. `pass` needs every step `passed`; a skipped step does not count. A report that breaks a rule is refused whole. A step is a top-level list item of the procedure, numbered or bulleted. A procedure with no list items cannot be checked for coverage, so its Story is parked on `needs-human` without a bench run.
- **No valid report is an infrastructure failure, never a verdict.** Nothing is written, no Attempt is spent, and a later Tick runs the bench again.
- **The report is recorded before it is acted on.** If the Story could not be closed after a recorded `pass` for the current anchor, a later Tick finishes from the record without driving the bench again. The record is validated again first, and one that breaks the contract is ignored.
- **A passing Orphan Story is merged, then closed.** An Orphan waits for the bench unmerged, and every dependant reads a closed Orphan as "in the base branch". It is merged only if its pull request's head is still the anchor and the completion gate still holds, and the merge itself is bound to that commit. Otherwise the Story is parked on `needs-human`. A Feature Story is already merged into its Feature Branch, so it is only closed.
- **The Orphan is not brought up to date with its base first, unlike ADR-0011.** That would create a commit the bench never saw. If the base moved after the anchor, a merge that GitHub accepts is taken without another bench run. A human who closed the Story by hand accepted the same risk.
- **A long procedure continues across Ticks (#187).** A Tick is never held open for one. A `continuing` report must name a `next_check` in the future. The Story keeps `state:awaiting-bench`, and selection skips it until then. The next Bench Agent is given every earlier valid report for the same anchor and procedure text. The reports are the only memory of the run, so nothing else has to be stored. A new anchor starts a fresh run, because the earlier reports describe another commit. Each recorded report holds a digest of the procedure text it was run from. Editing the procedure in any way also starts a fresh run, because a result recorded for the old text shows nothing about the new one. A recorded `pass` for another text does not close the Story either.
- **`fail` and `needs-human` reports park the Story** on `needs-human`, with the report posted. #186 gives them their own outcomes.
- **Anchors and reports are believed only from trusted commenters** (owner, member, collaborator, or Ralph's own account). They decide what runs on real hardware, and anyone may comment on a public issue. A comment without author metadata is not trusted.

## Considered options

- *The implementation model verifies its own Story.* Rejected. It would judge the hardware by what it meant to write.
- *A third Model Profile for the bench.* Rejected for now. It adds an assignment and labels to every Story for no known need.
- *Letting the agent close the issue.* Rejected. The credential would sit in the process that also reads untrusted hardware output.
- *Counting an invalid report as a `fail`.* Rejected. It would send working code back for repair because of a formatting mistake.

## Consequences

- An enabled project lets an agent run commands on real hardware with no one watching. What it must never do belongs in the instructions file, and physical limits belong in the hardware.
- A bench that stays unreachable costs one Bench Agent invocation per Tick until it returns.
- The agent's evidence is a claim. It is published step by step so that a human can check it.
