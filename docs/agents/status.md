# The status overview — module notes

Notes for `lib/ralph_status.py` (`ralph --status`, PRD #196). Read this before changing it; it is part of
`AGENTS.md` (the root file is the index), split out so an agent loads only the notes
for the code it touches. Add a new learning here, in the file that owns it.

- **Shape** (#197). `collect()` asks systemd, the journal, git and `gh`;
  `build_report(observations, now)` is pure and returns the `ralph-status/v1` document;
  `render_text(report)` reads only that document. `--json` prints it. Put a new rule in
  `build_report`, a new question in `collect`, and never collect in a renderer. The document
  is the contract: times are ISO 8601 in UTC, and only the text view converts to local time.
- **Exit codes**: 0 nothing needs attention, 3 something does, 2 bad usage or systemd or the
  crontab could not be asked (never a clean report), 1 is left to a crash. With PATHs a missing
  systemd is only noted (`systemd_error`): Loops run by cron or by hand are what they are for.
- **Strictly read-only.** No Tick lock, fetch, push or GitHub write, so it is safe while Ticks run
  and is not in `RALPH_FENCED`. Do not call `ralph_slot.clone_id` here: it creates a file.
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
- **Unreadable repository**: missing directory, not a git repository, or `gh repo view` failing
  (no origin, network or login). It is an error in that Loop's section; its Slots still show.
  `_run` drops the caller's `GIT_DIR` and `GH_REPO`: `gh` prefers `GH_REPO` over its cwd, so every
  Loop would get that one repository's answer.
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
