# Replay — module notes

Notes for `lib/ralph_replay.py`, `prompts/replay.v1.md`, `schema/replay-case.schema.json` and
`replay/cases/`. Read this before changing them; it is part of `AGENTS.md` (the root file is the
index), split out so an agent loads only the notes for the code it touches. Add a new learning
here, in the file that owns it.

- `ralph --replay` (#205) is an operator's measurement, never part of a Tick. It reuses only the
  pure halves of the Loop: `ralph_review_context.bundle_for`, `ralph_review_round.conduct` and
  `ralph_review_respond.conduct`, with a `publish` that does nothing and the comments kept in
  memory. Never call `run_round`, `respond_to_review`, model assignment or the Token Ledger from
  here: they publish, or change live state.
- Pure: `resolve_pairing`, `score_findings`, `usage_rows` and
  `render_report`. Side effects: `Workspace`, `ensure_commits` (the only network access, a fetch
  of a pinned commit the clone lacks), `Replay`, and the run-directory helpers. Keep new scoring
  or report logic on the pure side.
- **Isolation** is `Workspace` + `isolated_env`. A checkout is `git init` plus a fetch of one
  pinned commit from the local clone, so the solution is not in its history and there is no
  remote. The child environment drops `RALPH_*`, `GIT_*`, the GitHub tokens and the SSH agent,
  and allows only the `file` git protocol. HOME stays, because the provider's login lives there;
  an agent can therefore still read the operator's disk. Checks run in the same environment, which
  also drops `PYTHONOPTIMIZE`: it would strip the `assert`s that shipped checks score with.
- `replay.json` is the record. Every planned run is written as `not-started` first, set to
  `interrupted` before it launches, and settled afterwards; a usage event is recorded as
  unavailable before each launch. A SIGKILL therefore leaves an honest record (and its
  `ralph-replay-work-*` directory under the temp directory). The report is always rendered from
  the files.
- Only round one's findings are scored: later rounds judge a reworked patch. A finding that
  matches no confirmed one is `unconfirmed`, not wrong.
- **Writing a case**: `base` is the merge base of the reviewed head, `reference` the merge commit.
  Score through the CLI or a whole Tick, because a hidden unit test that calls an internal name
  fails a correct solution that chose another. Files named in `files` come from `reference`. If
  one of them assumes a name the Story does not give, relax it in `run` (case 194 does) or say
  so in the case. Unticked boxes only, and never mention the checks in the Story text: agents
  see it.
- Prove a case with `--check-cases`, then score its reviewed head too: it should fail only the
  check for its confirmed finding. For 173, 190 and 194 it does.
- The gate runs `test/unit/test_replay.py` against a throwaway repository with scripted provider
  CLIs. It never runs `--check-cases`, which needs the pinned commits that a shallow CI clone
  lacks.
