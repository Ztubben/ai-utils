# An In Review Story is brought up to date with its base just before it completes

A Story whose pull request fell behind its base used to merge on stale evidence: its checks and its review had judged code that no longer matched the base it landed on. Once it conflicted, it failed to merge on every Tick (#139 / PR #160). GitHub also starts no CI on a conflicting pull request, because there is no trial merge to run on, so the Story could never become ready either (PRs #212, #215 and #218).

## Decisions

- **The update is the last step before completion.** When everything else about a Story is ready, the Tick fetches the pull request's base (`main`, or the Feature Branch) and checks that the head contains it. If so, the Story completes as before. If not, the Tick merges the base in and waits for CI on the new head. If the base moves again meanwhile, the Tick updates again.
- **A conflicting pull request goes straight to that step.** GitHub reporting it as conflicting is enough, whatever else is outstanding except a human decision not yet acted on. It can never become ready by waiting, and a review of a head that must change is a wasted invocation.
- **Always a merge, never a rebase or a force-push.** The merge commit's first parent is the exact reviewed head, and it is published through the local Story branch, by name, to the pull request's own head ref. The reviewed head stays an ancestor, so the append-only rule holds. The push is fenced on the Claim. If the local Story branch holds commits that are not in the pull request, the update is refused and neither branch moves.
- **The merge never touches the Slot's working tree.** It is computed on objects (`git merge-tree --write-tree`, then `git commit-tree`), so a conflict cannot leave markers or a half-finished merge behind. This needs git 2.38 or newer.
- **CI never carries over. Review and approval may.** The model review and a human approval carry to the new head only when the merge was clean and `git patch-id --stable` of the Story's own change is the same before and after. This is ADR-0010's rule. The Story's own change is the diff from its merge base with the freshly fetched base branch. The record on the new head names the head the review and the approval were originally given on.
- **Otherwise a new review round judges the new head.** `review.max_rounds` bounds one disagreement: the count restarts at the last approving review or human decision (a Request changes too, since #227). Otherwise a Story approved in its last round would be reported as a deadlock with nothing unsettled. An update by itself does not restart it.
- **An approval of a protected change outlives a changed patch if its own part did not change.** The Story's patch to its protected paths is compared separately, against the head the human approved. If it is the same, no new approval is asked for, but it does not stand in for the new model review. The update record only points at that approval: without the recorded approval itself, the hold stays.
- **Unread facts never carry.** An empty or unreadable patch matches nothing.
- **A conflict parks the Story.** It gets `needs-human`, naming the base and the conflicted paths. It is not an Attempt and does not count toward the circuit breaker. A follow-up Story gives the Implementation Agent one try first.

## Considered options

- *A new review round and a new approval after every update.* This was the first version of #168. Rejected. With several Slots the base moves often, and each move would cost an invocation and a person's attention over a change that is identical.
- *Rebasing onto the base.* Rejected. It strands the review threads, checks and records that cite the reviewed commit.
- *A merge lock between Slots.* Rejected. Updating once more is cheaper than coordinating, and a lock would be held for as long as CI runs.
- *Trusting the `baseRefOid` GitHub reports.* Rejected. It is not the base's current tip: PR #215 still reported `3465ab9` when `main` was at `3d28208`.

## Consequences

- `git patch-id` ignores line numbers, so a base change elsewhere in the same file still carries. It includes context lines, so a base change next to the Story's own does not.
- The check and the merge are not atomic. "Require branches to be up to date before merging" closes that gap, and may be turned on once this has landed.
