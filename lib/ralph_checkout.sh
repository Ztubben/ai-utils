# Shared by the Tick and review fix launches. Caller supplies log().
# Put the checkout on the Story's own branch before anything else touches git
# (#121). The tick used to sync and merge into whatever HEAD the previous
# iteration left behind -- another Story's branch, of another Feature -- and a
# conflict there left markers in the .ralph.yml every later tick validates.
#   - origin has the branch: check it out hard-synced to origin, so a human
#     rewrite wins (ADR-0006) -- unless the local branch is origin plus commits
#     nobody pushed yet, which are kept;
#   - only the local branch exists: continue on it;
#   - neither: cut it from origin/<what it is cut from>, falling back to
#     origin/<base> while a Feature branch does not exist yet.
# Uncommitted changes to tracked files are discarded, as the hard sync always
# did, but named first. Returns non-zero when the checkout could not be moved.
checkout_story_branch() {
  local branch="$1" cut_from="$2" base="$3" dirty from
  git fetch -q origin || log "could not fetch origin; working from the local refs"
  dirty="$(git status --porcelain --untracked-files=no)"
  if [[ -n "$dirty" ]]; then
    log "discarding uncommitted changes left in the checkout: $(cut -c4- <<<"$dirty" | paste -sd' ' -)"
    git reset -q --hard || return 1
  fi
  if git rev-parse -q --verify "refs/remotes/origin/$branch" >/dev/null; then
    if git rev-parse -q --verify "refs/heads/$branch" >/dev/null \
       && git merge-base --is-ancestor "origin/$branch" "refs/heads/$branch"; then
      git checkout -q "$branch" || return 1
    else
      git checkout -q --no-track -B "$branch" "origin/$branch" || return 1
    fi
  elif git rev-parse -q --verify "refs/heads/$branch" >/dev/null; then
    log "origin has no $branch; continuing from the local branch"
    git checkout -q "$branch" || return 1
  else
    from="origin/$cut_from"
    git rev-parse -q --verify "refs/remotes/$from" >/dev/null || from="origin/$base"
    log "creating $branch from $from"
    git checkout -q --no-track -b "$branch" "$from" || return 1
  fi
}
