#!/usr/bin/env bats
# Orchestration tests for the Ralph tick loop (US-011, ADR-0002/0004).
#
# These drive bin/ralph.sh against a fake binary for every provider plus mocked
# `gh` and `git` on PATH. bats is auto-detected by test/run.sh; the same contract
# is also exercised by the stdlib-unittest gate test/unit/test_orchestrate.py
# (the executed gate where bats is not installed), which additionally covers
# selecting each provider adapter from the model catalog (#45) and role
# alternation across newly started stories (#47).

setup() {
  REPO_ROOT="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
  RALPH_SH="$REPO_ROOT/bin/ralph.sh"
  # bats < 1.4 does not provide BATS_TEST_TMPDIR; make our own and clean it up.
  if [[ -z "${BATS_TEST_TMPDIR:-}" ]]; then
    BATS_TEST_TMPDIR="$(mktemp -d)"
    RALPH_OWN_TMPDIR="$BATS_TEST_TMPDIR"
  fi
  SP="$BATS_TEST_TMPDIR/sp"
  MB="$SP/mockbin"
  mkdir -p "$SP/.git" "$SP/ghq" "$MB"
  cp "$REPO_ROOT/test/fixtures/config/valid/full.yml" "$SP/.ralph.yml"

  export RALPH_LOG="$SP/ralph.log"
  export RALPH_GH_QUEUE_DIR="$SP/ghq"
  export RALPH_SESSION_LIMIT_EXIT=91
  # The tick is often launched *by* a Ralph iteration, whose environment names
  # the real CLI and its in-flight story; inheriting those would drive the live
  # claude binary instead of the mock on PATH.
  export RALPH_CLAUDE=claude
  unset RALPH_ITERATION_ACTION RALPH_ITERATION_ISSUE RALPH_SESSION_LIMIT_MARKER \
        RALPH_CONFIG RALPH_MAX_ITERATIONS RALPH_CLI \
        RALPH_TOOLING_COMMIT RALPH_TOOLING_KIND RALPH_TOOLING_MOUNT
  export PATH="$MB:$PATH"
  # A tick that is itself running Ralph exports the provider binary overrides;
  # inherited, they would win over the fakes on PATH and this suite would launch
  # a *real* agent. The mocks are the only providers a test may run.
  unset RALPH_CLAUDE RALPH_CODEX

  cat >"$MB/gh" <<'EOF'
#!/usr/bin/env bash
echo "gh $*" >> "$RALPH_LOG"
if [[ "$1 $2" == "issue list" ]]; then
  n=$(cat "$RALPH_GH_QUEUE_DIR/counter" 2>/dev/null || echo 0)
  echo $((n + 1)) > "$RALPH_GH_QUEUE_DIR/counter"
  f="$RALPH_GH_QUEUE_DIR/$n.json"
  if [[ -f "$f" ]]; then cat "$f"; else echo "[]"; fi
elif [[ "$1 $2" == "issue view" ]]; then
  if [[ -f "$RALPH_GH_QUEUE_DIR/issue-$3.json" ]]; then
    cat "$RALPH_GH_QUEUE_DIR/issue-$3.json"
  elif [[ -f "$RALPH_GH_QUEUE_DIR/story.json" ]]; then
    cat "$RALPH_GH_QUEUE_DIR/story.json"
  else
    # No record pinned: answer the issue as a queued backlog has it.
    python3 - "$RALPH_GH_QUEUE_DIR" "$3" <<'PY'
import glob, json, os, sys
for path in sorted(glob.glob(os.path.join(sys.argv[1], "[0-9]*.json"))):
    with open(path) as fh:
        for issue in json.load(fh):
            if str(issue.get("number")) == sys.argv[2]:
                print(json.dumps(issue))
                sys.exit(0)
sys.exit(1)
PY
  fi
elif [[ "$1 $2" == "pr list" && " $* " == *" --state merged "* ]]; then
  # A Feature's merged Story pull requests, whose reviews it inherits (#172).
  cat "$RALPH_GH_QUEUE_DIR/merged-prs.json" 2>/dev/null || echo '[]'
elif [[ "$1 $2" == "pr list" ]]; then
  echo '[]'
elif [[ "$1 $2" == "pr view" ]]; then
  cat "$RALPH_GH_QUEUE_DIR/feature-pr.json"
fi
EOF
  for provider in claude codex; do
    cat >"$MB/$provider" <<EOF
#!/usr/bin/env bash
cat > /dev/null
echo "$provider \$* action=\${RALPH_ITERATION_ACTION:-} issue=\${RALPH_ITERATION_ISSUE:-}" >> "\$RALPH_LOG"
[[ -n "\${RALPH_AGENT_EMIT:-}" ]] && printf '%s\n' "\$RALPH_AGENT_EMIT"
exit "\${RALPH_AGENT_EXIT:-0}"
EOF
    chmod +x "$MB/$provider"
  done
  # The tick runs in a Slot (#134): a worktree of the clone, resolved through
  # the git common directory and the clone's main worktree. Both are answered
  # from the environment, not from $PWD, because the tick is run with a cd.
  export RALPH_MOCK_SUPERPROJECT="$SP"
  export RALPH_MOCK_COMMON_DIR="$SP/.git"
  export RALPH_SLOT_DIR="$SP/slot"
  unset RALPH_SLOT
  cat >"$MB/git" <<'EOF'
#!/usr/bin/env bash
echo "git $*" >> "$RALPH_LOG"
if [[ "$1" == "mktree" || "$1" == "commit-tree" ]]; then
  cat >/dev/null
  echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
  exit 0
fi
# The Claim this tick holds has to be readable *after* it is taken: every
# mutation of the unit is fenced on it (#139), so a mock that answered an
# empty namespace right after accepting the claim push would report the Claim
# lost and end every tick at its first write. Still no coordination semantics
# -- real races are test_claim.py's -- only a push this mock remembers.
CLAIMS="$RALPH_MOCK_COMMON_DIR/mock-claims"
if [[ "$1" == "push" && "$*" == *refs/ralph/claims/* ]]; then
  mkdir -p "$CLAIMS"
  spec="${@: -1}"
  if [[ "$spec" == :* ]]; then
    rm -f "$CLAIMS/${spec##*/}"
  else
    : > "$CLAIMS/${spec##*/}"
  fi
  exit 0
fi
if [[ "$1" == "ls-remote" && "${@: -1}" == refs/ralph/claims/* ]]; then
  n="${@: -1}"; n="${n##*/}"
  if [[ "$n" != "*" && -e "$CLAIMS/$n" ]]; then
    printf '%s\trefs/ralph/claims/%s\n' aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa "$n"
  fi
  exit 0
fi
if [[ "$1" == "show" && "$*" == *aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa* ]]; then
  # The lease that object id stands for: this Slot's own, unexpired.
  printf '{"expiry":%s,"holder":"%s:%s"}\n' "$(( $(date +%s) + 600 ))" \
         "$(hostname)" "${RALPH_SLOT:-1}"
  exit 0
fi
if [[ "$1" == "show" && "$2" == refs/heads/*:.ralph.yml ]]; then
  cat "$RALPH_MOCK_SUPERPROJECT/.ralph.yml"  # the Feature head's config (#190)
  exit 0
fi
if [[ "$1" == "worktree" ]]; then
  case "$2" in
    list) echo "worktree $RALPH_MOCK_SUPERPROJECT" ;;
    add)
      # Just enough linked worktree for a tick to work inside: a `.git` file
      # pointing at an admin dir whose `commondir` leads back (so
      # --git-common-dir and the alternation phase both resolve), and the
      # superproject's config visible in it.
      for a in "$@"; do
        [[ "$a" == /* ]] && slot="$a" && break
      done
      admin="$RALPH_MOCK_COMMON_DIR/worktrees/$(basename "$slot")"
      mkdir -p "$slot" "$admin"
      echo "gitdir: $admin" > "$slot/.git"
      echo "../.." > "$admin/commondir"
      ln -sf "$RALPH_MOCK_SUPERPROJECT/.ralph.yml" "$slot/.ralph.yml" ;;
  esac
  exit 0
fi
if [[ "$1" == "rev-parse" ]]; then
  if [[ "$2" == "--verify" && -f "$RALPH_GH_QUEUE_DIR/feature-head" ]]; then
    cat "$RALPH_GH_QUEUE_DIR/feature-head"
    exit 0
  fi
  for a in "$@"; do
    if [[ "$a" == "--git-common-dir" ]]; then
      echo "$RALPH_MOCK_COMMON_DIR"
      exit 0
    fi
    if [[ "$a" == "--show-toplevel" ]]; then
      # Which working tree the caller stands in: reuse accepts a Slot only
      # when it is a worktree *root*, never a directory of one (#134).
      if [[ "$(pwd)" == "$RALPH_SLOT_DIR"* ]]; then
        echo "$RALPH_SLOT_DIR"
      else
        echo "$RALPH_MOCK_SUPERPROJECT"
      fi
      exit 0
    fi
  done
fi
exit 0
EOF
  chmod +x "$MB/gh" "$MB/git"
}

teardown() {
  if [[ -n "${RALPH_OWN_TMPDIR:-}" ]]; then
    rm -rf "$RALPH_OWN_TMPDIR"
  fi
}

# How many agent iterations the tick launched, whichever provider ran.
agent_calls() {
  grep -cE '^(claude|codex) ' "$RALPH_LOG" 2>/dev/null || true
}

# A story issue in `gh --json` shape. $1=number $2=state $3=type(default afk).
story() {
  local n="$1" state="$2" type="${3:-afk}"
  printf '{"number":%d,"title":"Story %d","labels":[{"name":"type:%s"},{"name":"prio:1"},{"name":"state:%s"}],"body":"## Acceptance Criteria\\n- [ ] x\\n\\nParent: None\\nDepends on: None\\n","state":"OPEN"}' \
    "$n" "$n" "$type" "$state"
}

@test "an overlapping tick in the same slot exits immediately" {
  echo "[$(story 7 ready)]" > "$SP/ghq/0.json"
  exec 8>"$SP/.git/ralph-tick-slot-1.lock"
  flock -n 8
  run bash -c "cd '$SP' && '$RALPH_SH'"
  flock -u 8
  [ "$status" -eq 0 ]
  [[ "$output" == *"already running in slot 1"* ]]
  ! grep -qE '^(claude|codex) ' "$RALPH_LOG" 2>/dev/null
}

@test "resume-first: an in-progress story is resumed before ready work" {
  echo "[$(story 5 in-progress),$(story 7 ready)]" > "$SP/ghq/0.json"
  echo "[]" > "$SP/ghq/1.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [ "$(agent_calls)" -eq 1 ]
  grep -q 'action=resume issue=5' "$RALPH_LOG"
}

@test "works multiple eligible stories in sequence" {
  # Queue: dry-run -> freshness -> dry-run -> freshness -> dry-run(no-work)
  echo "[$(story 7 ready),$(story 8 ready)]" > "$SP/ghq/0.json"
  echo "[$(story 7 ready),$(story 8 ready)]" > "$SP/ghq/1.json"
  echo "[$(story 8 ready)]" > "$SP/ghq/2.json"
  echo "[$(story 8 ready)]" > "$SP/ghq/3.json"
  echo "[]" > "$SP/ghq/4.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [ "$(agent_calls)" -eq 2 ]
}

@test "session-limit exhaustion checkpoints via Handoff and ends cleanly" {
  echo "[$(story 5 in-progress)]" > "$SP/ghq/0.json"
  story 5 in-progress > "$SP/ghq/story.json"
  RALPH_AGENT_EXIT=91 run bash -c "cd '$SP' && RALPH_AGENT_EXIT=91 '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [ "$(agent_calls)" -eq 1 ]
  grep -q 'issue comment 5' "$RALPH_LOG"
  [[ "$output" == *"session limit"* ]]
}

@test "current claude session-limit wording ends the tick without retrying" {
  # #65: the CLI signals the limit only in its output, with an ordinary failure
  # exit code rather than the legacy 91. One launch, then a Handoff.
  echo "[$(story 5 in-progress)]" > "$SP/ghq/0.json"
  story 5 in-progress > "$SP/ghq/story.json"
  run bash -c "cd '$SP' && RALPH_AGENT_EXIT=1 RALPH_AGENT_EMIT=\"You've hit your session limit · resets 9pm (Europe/Stockholm)\" '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [ "$(grep -c '^claude ' "$RALPH_LOG")" -eq 1 ]
  grep -q 'issue comment 5' "$RALPH_LOG"
  [[ "$output" == *"session limit"* ]]
}

@test "legacy usage-limit marker still ends the tick" {
  echo "[$(story 5 in-progress)]" > "$SP/ghq/0.json"
  story 5 in-progress > "$SP/ghq/story.json"
  run bash -c "cd '$SP' && RALPH_AGENT_EMIT='Claude usage limit reached.' '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [ "$(grep -c '^claude ' "$RALPH_LOG")" -eq 1 ]
  grep -q 'issue comment 5' "$RALPH_LOG"
}

# Point $RALPH_CLI at a `ralph` that has lost one subcommand; everything else
# delegates to the real bin/ralph. $2=hide it from --help too (what the tick's
# preflight reads). lib/schema/prompts are linked beside it because bin/ralph
# and read_base_branch resolve them relative to their own location.
break_subcommand() {
  local sub="$1" hide="${2:-false}" home="$SP/fakehome"
  mkdir -p "$home/bin"
  local shared
  for shared in lib schema prompts; do
    [[ -e "$home/$shared" ]] || ln -s "$REPO_ROOT/$shared" "$home/$shared"
  done
  cat >"$home/bin/ralph" <<EOF
#!/usr/bin/env bash
if [[ "\$1" == "$sub" ]]; then
  echo "ralph: unknown command: $sub" >&2
  exit 2
fi
out="\$("$REPO_ROOT/bin/ralph" "\$@")"; rc=\$?
if $hide && [[ "\$1" == "--help" || "\$1" == "-h" || -z "\${1:-}" ]]; then
  printf '%s\n' "\$out" | grep -vF -- "$sub"
else
  printf '%s\n' "\$out"
fi
exit "\$rc"
EOF
  chmod +x "$home/bin/ralph"
  export RALPH_CLI="$home/bin/ralph"
}

@test "a ralph missing --launch-agent refuses to tick before labelling a story" {
  break_subcommand --launch-agent true
  echo "[$(story 7 ready)]" > "$SP/ghq/0.json"
  echo "[]" > "$SP/ghq/1.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 2 ]
  [[ "$output" == *"--launch-agent"* ]]
  [[ "$output" == *"refusing to tick"* ]]
  ! grep -qE '^(claude|codex) ' "$RALPH_LOG" 2>/dev/null
  ! grep -q 'gh issue edit' "$RALPH_LOG" 2>/dev/null
}

@test "a launcher that cannot run an agent ends the tick instead of spinning" {
  break_subcommand --launch-agent
  echo "[$(story 5 in-progress)]" > "$SP/ghq/0.json"
  echo "[$(story 5 in-progress)]" > "$SP/ghq/1.json"
  echo "[]" > "$SP/ghq/2.json"
  story 5 in-progress > "$SP/ghq/story.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 1 ]
  [[ "$output" == *"ending tick"* ]]
  ! grep -qE '^(claude|codex) ' "$RALPH_LOG" 2>/dev/null
  [ "$(grep -c 'ralph: resume #5' <<<"$output")" -eq 1 ]
}

@test "halt on needs-human without launching an iteration" {
  # The circuit breaker's mark: needs-human on a state:blocked story (#114).
  printf '[{"number":9,"title":"S","labels":[{"name":"type:afk"},{"name":"prio:1"},{"name":"state:blocked"},{"name":"needs-human"}],"body":"## Acceptance Criteria\\n- [ ] x\\n\\nParent: None\\nDepends on: None\\n","state":"OPEN"},%s]' "$(story 10 ready)" > "$SP/ghq/0.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [[ "$output" == *"halt"* ]]
  ! grep -qE '^(claude|codex) ' "$RALPH_LOG" 2>/dev/null
}

@test "start moves a ready story to state:in-progress before iterating" {
  echo "[$(story 7 ready afk)]" > "$SP/ghq/0.json"
  echo "[]" > "$SP/ghq/1.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  grep -q 'gh issue edit 7 --add-label state:in-progress --remove-label state:ready' "$RALPH_LOG"
}

@test "resume does not re-label an already in-progress story" {
  echo "[$(story 5 in-progress afk)]" > "$SP/ghq/0.json"
  echo "[]" > "$SP/ghq/1.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  ! grep -q 'gh issue edit' "$RALPH_LOG"
}

@test "a green AFK story opens a marked PR and enters In Review" {
  echo "[$(story 7 ready afk)]" > "$SP/ghq/0.json"
  echo "[]" > "$SP/ghq/1.json"
  story 7 in-progress afk > "$SP/ghq/story.json"
  run bash -c "cd '$SP' && RALPH_AGENT_EMIT=RALPH-STORY-COMPLETE '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [ "$(agent_calls)" -eq 1 ]
  grep -q 'gh pr create.*ralph-managed-pr:v1' "$RALPH_LOG"
  grep -q 'state:in-review' "$RALPH_LOG"
  ! grep -q 'gh pr merge' "$RALPH_LOG"
  ! grep -q 'gh issue close 7' "$RALPH_LOG"
}

@test "a green HIL story opens a marked PR and enters In Review" {
  echo "[$(story 5 in-progress hil)]" > "$SP/ghq/0.json"
  echo "[]" > "$SP/ghq/1.json"
  story 5 in-progress hil > "$SP/ghq/story.json"
  run bash -c "cd '$SP' && RALPH_AGENT_EMIT=RALPH-STORY-COMPLETE '$RALPH_SH'"
  [ "$status" -eq 0 ]
  grep -q 'gh pr create' "$RALPH_LOG"
  grep -q 'ralph-managed-pr:v1' "$RALPH_LOG"
  grep -q 'state:in-review' "$RALPH_LOG"
  ! grep -q 'state:awaiting-bench' "$RALPH_LOG"
  ! grep -q 'gh pr merge' "$RALPH_LOG"
  ! grep -q 'gh issue close' "$RALPH_LOG"
}

# -- Completion pass (ADR-0006, US-029) --

# A PRD issue in `gh --json` shape. $1=number, $2=title-slug.
prd() {
  local n="$1" slug="${2:-eligible-feature}"
  printf '{"number":%d,"title":"PRD: %s","labels":[{"name":"prd"},{"name":"state:ready"}],"body":"## What to build\\nA feature.\\n\\nParent: None\\nDepends on: None\\n","state":"OPEN"}' \
    "$n" "$slug"
}

mock_feature_checks() {
  echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa > "$SP/ghq/feature-head"
  cat > "$SP/ghq/feature-pr.json" <<'EOF'
{"headRefOid":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","statusCheckRollup":[{"context":"build","state":"SUCCESS"},{"context":"test","state":"SUCCESS"},{"context":"ralph/model-review","state":"SUCCESS"}]}
EOF
  # Story #11 merged into the Feature through a reviewed pull request, so the
  # Feature pull request inherits its model review (#172).
  cat > "$SP/ghq/merged-prs.json" <<'EOF'
[{"number":111,"body":"<!-- ralph-managed-pr:v1 -->\n\nRefs #11\n","headRefOid":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","statusCheckRollup":[{"context":"ralph/model-review","state":"SUCCESS"}]}]
EOF
}

@test "tick with an eligible PRD runs the completion pass end-to-end" {
  mock_feature_checks
  # Queue 0: no stories (dry-run → no-work)
  echo "[]" > "$SP/ghq/0.json"
  # Queue 1: backlog with eligible PRD #10 (ready-features scan)
  echo "[$(prd 10),$(story 11 ready afk | sed 's/"state":"OPEN"/"state":"CLOSED"/;s/Parent: None/Parent: #10/')]" \
    > "$SP/ghq/1.json"
  # Queue 2: the same backlog again -- --complete-feature reads it to check
  # the Feature's HIL Stories before integrating (PRD #69).
  cp "$SP/ghq/1.json" "$SP/ghq/2.json"
  # issue view returns the PRD for --complete-feature
  prd 10 > "$SP/ghq/story.json"
  # Mock make for gating steps
  cat >"$MB/make" <<'MKEOF'
#!/usr/bin/env bash
echo "make $*" >> "$RALPH_LOG"
exit 0
MKEOF
  chmod +x "$MB/make"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [[ "$output" == *"no eligible work"* ]]
  [[ "$output" == *"completion pass"* ]]
  # The completion pass should invoke gh pr create + gh pr merge + gh issue close
  grep -q 'gh pr create' "$RALPH_LOG"
  grep -q 'gh pr merge' "$RALPH_LOG"
  grep -q 'gh issue close 10' "$RALPH_LOG"
}

# #120: the story loop ends early far more often than it runs dry (a Story
# left in review, a session limit, a halt), and the completion pass used to
# sit only after a clean exit -- so a finished Feature starved behind story work.
eligible_prd_backlog() {
  echo "[$(prd 10),$(story 11 ready afk | sed 's/"state":"OPEN"/"state":"CLOSED"/;s/Parent: None/Parent: #10/')]"
}

mock_make() {
  cat >"$MB/make" <<'MKEOF'
#!/usr/bin/env bash
echo "make $*" >> "$RALPH_LOG"
exit 0
MKEOF
  chmod +x "$MB/make"
}

@test "a halted tick still runs the completion pass (#120)" {
  mock_feature_checks
  # The breaker's halt: needs-human on a state:blocked story (#114).
  echo "[$(story 5 blocked | sed 's/{"name":"prio:1"}/{"name":"prio:1"},{"name":"needs-human"}/')]" > "$SP/ghq/0.json"
  eligible_prd_backlog > "$SP/ghq/1.json"   # --ready-features
  eligible_prd_backlog > "$SP/ghq/2.json"   # --complete-feature's HIL check
  prd 10 > "$SP/ghq/story.json"
  mock_make
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [[ "$output" == *"loop halted"* ]]
  [[ "$output" == *"completion pass"* ]]
  grep -q 'gh pr merge' "$RALPH_LOG"
  grep -q 'gh issue close 10' "$RALPH_LOG"
}

@test "a tick ended by a session limit still runs the completion pass (#120)" {
  mock_feature_checks
  echo "[$(story 5 in-progress)]" > "$SP/ghq/0.json"
  echo "[$(story 5 in-progress)]" > "$SP/ghq/1.json"   # --needs-freshness
  eligible_prd_backlog > "$SP/ghq/2.json"
  eligible_prd_backlog > "$SP/ghq/3.json"
  story 5 in-progress > "$SP/ghq/story.json"
  prd 10 > "$SP/ghq/issue-10.json"
  mock_make
  run bash -c "cd '$SP' && RALPH_AGENT_EXIT=91 '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [[ "$output" == *"session limit"* ]]
  [[ "$output" == *"eligible PRD #10"* ]]
}

@test "tick with no eligible PRD behaves exactly as today" {
  # Queue 0: no stories (dry-run → no-work)
  echo "[]" > "$SP/ghq/0.json"
  # Queue 1: no eligible PRDs (ready-features scan returns empty)
  echo "[]" > "$SP/ghq/1.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [[ "$output" == *"no eligible work"* ]]
  ! grep -q 'gh pr create' "$RALPH_LOG" 2>/dev/null
  ! grep -q 'complete-feature' "$RALPH_LOG" 2>/dev/null
}

@test "the Story's own branch is fetched and checked out at iteration start" {
  echo "[$(story 7 ready)]" > "$SP/ghq/0.json"
  echo "[]" > "$SP/ghq/1.json"
  # Queue 2: empty for ready-features scan
  echo "[]" > "$SP/ghq/2.json"
  story 7 ready > "$SP/ghq/story.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  # The tick fetches, then checks out the Story's branch -- never whatever HEAD
  # was -- before the iteration runs (#121; real-git cases in story_branch.bats).
  fetch="$(grep -n '^git fetch -q origin' "$RALPH_LOG" | head -n1 | cut -d: -f1)"
  checkout="$(grep -n '^git checkout .*ralph/7-story-7' "$RALPH_LOG" | head -n1 | cut -d: -f1)"
  agent="$(grep -nE '^(claude|codex) ' "$RALPH_LOG" | head -n1 | cut -d: -f1)"
  [ -n "$fetch" ] && [ -n "$checkout" ] && [ -n "$agent" ]
  [ "$fetch" -lt "$checkout" ] && [ "$checkout" -lt "$agent" ]
  ! grep -q '^git reset --hard' "$RALPH_LOG"
}

@test "a partial iteration (no done-signal) is not promoted" {
  echo "[$(story 7 ready afk)]" > "$SP/ghq/0.json"
  echo "[]" > "$SP/ghq/1.json"
  story 7 ready afk > "$SP/ghq/story.json"
  run bash -c "cd '$SP' && '$RALPH_SH'"
  [ "$status" -eq 0 ]
  [ "$(agent_calls)" -eq 1 ]
  ! grep -q 'gh pr merge' "$RALPH_LOG"
  ! grep -q 'gh pr create' "$RALPH_LOG"
}
