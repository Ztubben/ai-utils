# The status overview — module notes

Notes for `lib/ralph_status.py` (`ralph --status`, PRD #196). Read this before changing it; it is part of
`AGENTS.md` (the root file is the index), split out so an agent loads only the notes
for the code it touches. Add a new learning here, in the file that owns it.

- **Shape** (#197). `collect()` asks systemd, the journal, git and `gh`;
  `build_report(observations, now)` is pure and returns the `ralph-status/v1` document;
  `render_text(report)` and `render_html(report)` read only that document. `--json` prints it. Put a new rule in
  `build_report`, a new question in `collect`, and never collect in a renderer. The document
  is the contract: times are ISO 8601 in UTC, and only the text view converts to local time.
- **Exit codes**: 0 nothing needs attention, 3 something does, 2 bad usage or systemd or the
  crontab could not be asked (never a clean report), the `--html` file not written or the `--serve`
  port not served, 1 is left to
  a crash. With PATHs a missing systemd is only noted (`systemd_error`): Loops run by cron or by hand
  are what they are for.
- **Strictly read-only.** No Tick lock, ref write, push or GitHub write, so it is safe while Ticks run
  and is not in `RALPH_FENCED`. Do not call `ralph_slot.clone_id` here: it creates a file; `read_clone_id` does not.
  `test_the_command_changes_nothing` compares both repositories and their origins before and
  after, and allows only listed read commands; extend that list on purpose, not to pass.
- **Discovery** is by `ExecStart` (`TICK_RE`: `bin/ralph.sh`, or `ralph --run`), over loaded units,
  unit files, and the units timers start (`ralph@N`). A template with no instance is not a Slot and
  is not shown, so a burst that was ended leaves nothing behind. `RALPH_SLOT` is read from the
  unit's `Environment=` only, not from an `EnvironmentFile=`. The script must be the command that
  runs, directly or through a `LAUNCHERS` entry (a shell, `env`, `flock`, ...): a path that is only
  an argument (`test -x .../bin/ralph.sh`) is no Loop. A new wrapper needs an entry there.
  Neither is a launcher told not to run it (`bash -n`, `-o noexec`, `--help`): `INERT_OPTIONS` and
  `INERT_SHELL_FLAGS`.
- **Health** GOTCHAs, all seen on a real systemd (249):
  (1) a oneshot Tick is `activating` while it runs, never `active`; `auto-restart` is the
  exception, a failed Tick waiting for its retry.
  (2) A restarted user manager (every WSL or machine restart) forgets each unit's last run and
  reports `Result=success` with no start time. That is `last_result: null` ("unknown"), never
  success; the last start then comes from the timer, whose stamp file survives.
  (3) `systemctl` prints times in the caller's zone, and `--timestamp=utc` skips
  `NextElapseUSecRealtime`; so it runs with `TZ=UTC`. `--timestamp=unix` needs a newer systemd.
  (4) A monotonic timer (`OnUnitActiveSec=`) has only `NextElapseUSecMonotonic`, a span since boot.
  (5) While its Tick runs, a timer may name no next elapse, or a past one: no attention item.
- **Timers.** A timer belongs to the service in its `Unit=`, whatever its own name. Disabled is
  flagged even while active (it ends at the next restart), and so is enabled but stopped. One
  working timer is enough.
- **Journal tail**: matched by `InvocationID` in two fields, `_SYSTEMD_INVOCATION_ID` (the Tick's
  output) and `USER_INVOCATION_ID` (the manager's own lines, which name the failure). Text from
  outside is stripped of control sequences in `render_text`; the document keeps it as read.
- **Backlog** (#199). `ralph_select.SCAN` is the read shared with `--dry-run`, and
  `next_tick` is `select_next` over it: never add a selection or halt rule here. Like a plain
  `--dry-run`, it leaves out Claims other Slots hold, so a real Tick may pass over that Story.
  GOTCHA: `SCAN` caps open and closed issues together at 1,000, so an old open issue can drop out.
  Everything listed or counted, and the fallback issue, comes from `OPEN_ISSUES` instead.
  A halt (`halted_by`) is every open issue in `SCAN` that `breaker_tripped` names, because one
  selection cannot see does not halt the Loop; `needs_human` is the rest. `counts` leaves out
  PRDs and Blockers. A pull request belongs to a Story as in the review round: the managed marker
  plus `Refs #N`, never its branch. The fallback issue is found by `ralph_fallback.find`. `backlog` is null when it could not be read, never empty.
- **Unreadable repository**: missing directory, not a git repository, or `gh repo view` or a
  listing failing (no origin, network or login). It is an error in that Loop's section; its Slots still show.
  `_run` drops the caller's `GIT_DIR` and `GH_REPO`: `gh` prefers `GH_REPO` over its cwd, so every
  Loop would get that one repository's answer.
- **Claims** (#198) come from `ralph_claim.py leases` (`all_claims`), the Claim module's own lease
  reading, run as a command so `_run`'s clean environment and time limit cover its git calls. A lease
  this clone has not seen is fetched by object id: that adds objects to the clone and nothing else.
  `_quiet_fetch` turns off what git config could add (maintenance, commit graph, submodules, prune).
  Claims that cannot be listed make the repository unreadable; one malformed lease is only a row.
- **Orphaned** means: this host, no running unit for that Slot, and the lease's `clone` is one a Loop
  here runs in (or is not recorded). `<host>:<slot>` names no clone, and a container may share the host
  name, so a Claim from an unknown clone is left to expire. Two GOTCHAs: a Tick can start while the
  report is collected, so units are asked again after the Claims (`active`); and a Tick started by
  hand has no unit, so a Claim that a heartbeat process on this machine renews is not orphaned.
  A heartbeat's command line has only issue numbers, which every repository reuses, so `renews`
  also matches its Slot and clone, read from `/proc/<pid>/cwd` and `environ` (`_read_heartbeats`).
  An expired Claim is one attention item, even when it is orphaned too.
- **Running work.** The Slot's worktree and branch come from `git worktree list`, never the
  checkout's `HEAD`. A Feature Story's Slot holds two Claims, its own and its PRD's: the branch
  picks the Story, and before a branch is checked out the one that is not the other's parent.
  The agent is the process *nearest* the unit's `MainPID` that runs a provider's CLI, since an agent's
  own children may run one too. A provider binary set in the unit's `Environment=` is honoured.
- **HTML view** (#201). Wording shared with the text view (`_slot_name`, `_slot_cells`, `_work_facts`, `_claim_cells`,
  `_decision`, `_backlog_groups`) sits above both renderers; change it there. Every text reaches the
  page through `_element` or `_escape`; never format one into markup. The page names no outside URL, so
  a pull request is `PR #N`, not a link, and a Content-Security-Policy lets it load nothing.
  `--html FILE` is the only thing the command writes, and it is written where the caller says.
- **Live page** (#202). `--serve PORT` answers from `Overview`, which collects only when asked and keeps
  the result, an error too, for `CACHE_SECONDS`; the page asks again after `REFRESH_SECONDS`, which must
  stay longer or a refresh shows the same report. Collection now runs many times in one process: a new
  cache in `collect` must be cleared there, as `_locate`'s is. No report is a page that says why (200),
  but a 503 at `/status.json`: a 200 there is always the document. Binding to 127.0.0.1 does not stop a
  web page whose host name was pointed there, so any other `Host` is refused. Ctrl-C ends with
  `os._exit`, because the pool's threads would hold a normal exit until the collection is done.
  The tests set `CACHE_SECONDS = 0` through `serve(cache=0)`; there is no option for it.
- **Outside systemd** (#200). `collect(given)` adds `lock_slots`: Slots and whether their Tick lock
  is held: the Slots that units and crontab entries name and, for given PATHs, also the
  `<repo>.ralph-slot-N` worktrees and any Slot whose lock is held. PATHs read the crontab too, because
  only an entry's `RALPH_LOCK_DIR` says where its lock is; `_one_each` merges the sources. A Slot that also has a unit is the unit's row only, and
  a held lock turns an idle unit `running`: a Tick started by hand uses the same Slot (seen live).
  A row without a unit has `unit: null` and never a `timer` item or a last result, because nothing records
  one: `failed` cannot be seen there.
- **One repository, one Loop.** `_locate` maps any path into a clone (a Slot, a symlink, a
  subdirectory) to its main worktree, and each unit's `WorkingDirectory` is rewritten to that, so
  every source and every key of `repositories` agrees. For a submodule git names the git directory
  as the main worktree; the toplevel is reported instead, while Slots still sit beside the former.
- **Lock state** is read from `/proc/PID/fd` and `fdinfo`, never by trying the lock: a `flock -n`,
  even shared, would make a Tick starting at that moment exit. `/proc/locks` will not do: it hides
  a lock taken by an exited `flock` inside a container, and names another device on btrfs. Another
  user's Tick is not visible and reads idle. The tests trap `fcntl.flock` and `flock` (`lock_trap`).
- **Crontab.** `crontab_ticks` follows `cd`, `env -C`, assignments and variable lines to the
  directory and environment the Tick starts with (`RALPH_SLOT`, `RALPH_LOCK_DIR`); it shares
  `_command_ticks` with the `ExecStart` rule. It is an approximation of a shell: a Tick inside a
  wrapper script is not found, so name its repository as a PATH.
- **Work and Claims outside systemd.** A `lock_slots` entry carries the same `path`, `branch`,
  `branch_issue` and `clone` as a unit's `slots` entry (`_read_slot`), so its row shows its Story, and
  a held lock keeps its Claims from being called orphaned. Locks are read again after the Claims
  (`active`), as units are. The clone id lives in the *lock directory*, so read it from the entry's own
  `RALPH_LOCK_DIR`. An idle unit's row that a held lock turns `running` shows the work of the
  `lock_slots` entry, not the unit's own `slots` entry: that Tick may use other directories.
  The agent is `unknown` when no unit runs the Tick: there is no `MainPID` to search from, so such an agent is never `stalled`.
