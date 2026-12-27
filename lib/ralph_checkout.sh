# Shared by the Tick and review fix launches. Caller supplies log().

# checkout_story_branch's exit code when origin keeps a merged leftover branch.
RC_MERGED_BRANCH_KEPT=3
# The commit it checked in that case. Slots share refs, so another Slot's fetch
# may move origin/<branch> at any time: never read the commit back from there.
MERGED_BRANCH_HEAD=""

# Is every commit of ref $2 in a merged pull request from branch $1?
# "No" whenever that cannot be told: unpushed work is never discarded on a guess.
story_branch_merged() {
  local branch="$1" ref="$2" number head
  while read -r number head; do
    [[ -n "$head" ]] || continue
    git cat-file -e "$head^{commit}" 2>/dev/null \
      || git fetch -q origin "refs/pull/$number/head" 2>/dev/null || true
    git merge-base --is-ancestor "$ref" "$head" 2>/dev/null && return 0
  done < <(gh pr list --state merged --head "$branch" --json number,headRefOid 2>/dev/null \
    | python3 -c 'import json, sys
for pr in json.load(sys.stdin):
    print(pr["number"], pr["headRefOid"])' 2>/dev/null)
  return 1
}

# Put the checkout on the Story's own branch before anything else touches git
# (#121). The tick used to sync and merge into whatever HEAD the previous
# iteration left behind -- another Story's branch, of another Feature -- and a
# conflict there left markers in the .ralph.yml every later tick validates.
#   - origin has the branch, but all of it was already merged: its deletion
#     after the merge is best-effort and failed, so it is deleted now (#186). It
#     has to go: a recut branch could only be pushed over it by force;
#   - origin has the branch: check it out hard-synced to origin, so a human
#     rewrite wins (ADR-0006) -- unless the local branch is origin plus commits
#     nobody pushed yet, which are kept;
#   - only the local branch exists: continue on it, unless all of it was already
#     merged (#186): a bench-failed Story is reworked on a fresh branch, not on
#     the leftover of the one whose squash its base already holds;
#   - neither: cut it from origin/<what it is cut from>, falling back to
#     origin/<base> while a Feature branch does not exist yet.
# Uncommitted changes to tracked files are discarded, as the hard sync always
# did, but named first. Returns non-zero when the checkout could not be moved:
# RC_MERGED_BRANCH_KEPT when origin would not delete a merged branch whose tip
# is still the commit that was checked, which MERGED_BRANCH_HEAD then names.
# A caller that cuts from the branch itself (a review fix) only ever wants that
# branch, so nothing is deleted for it.
checkout_story_branch() {
  local branch="$1" cut_from="$2" base="$3" dirty from stale
  MERGED_BRANCH_HEAD=""
  # --prune: a story branch another clone merged and deleted must not look alive.
  git fetch -q --prune origin || log "could not fetch origin; working from the local refs"
  dirty="$(git status --porcelain --untracked-files=no)"
  if [[ -n "$dirty" ]]; then
    log "discarding uncommitted changes left in the checkout: $(cut -c4- <<<"$dirty" | paste -sd' ' -)"
    git reset -q --hard || return 1
  fi
  if [[ "$cut_from" != "$branch" ]] \
     && stale="$(git rev-parse -q --verify "refs/remotes/origin/$branch")" \
     && story_branch_merged "$branch" "$stale"; then
    log "origin still has $branch, which was already merged; deleting it"
    # The lease: only the commit just judged, never one pushed since.
    if ! git push -q --force-with-lease="refs/heads/$branch:$stale" origin ":refs/heads/$branch"; then
      # Only a tip that is still the commit just judged is known to be merged.
      # One that moved, or cannot be read, is judged again by the next Tick.
      if [[ "$(git ls-remote origin "refs/heads/$branch" | cut -f1)" != "$stale" ]]; then
        log "$branch moved on origin, or origin cannot be read; not deleting it"
        return 1
      fi
      MERGED_BRANCH_HEAD="$stale"
      return "$RC_MERGED_BRANCH_KEPT"
    fi
  fi
  if git rev-parse -q --verify "refs/remotes/origin/$branch" >/dev/null; then
    if git rev-parse -q --verify "refs/heads/$branch" >/dev/null \
       && git merge-base --is-ancestor "origin/$branch" "refs/heads/$branch"; then
      git checkout -q "$branch" || return 1
    else
      git checkout -q --no-track -B "$branch" "origin/$branch" || return 1
    fi
  elif git rev-parse -q --verify "refs/heads/$branch" >/dev/null \
       && ! story_branch_merged "$branch" "refs/heads/$branch"; then
    log "origin has no $branch; continuing from the local branch"
    git checkout -q "$branch" || return 1
  else
    from="origin/$cut_from"
    git rev-parse -q --verify "refs/remotes/$from" >/dev/null || from="origin/$base"
    log "creating $branch from $from"
    git checkout -q --no-track -B "$branch" "$from" || return 1
  fi
}
