#!/usr/bin/env bash
# The only way a factory PR gets merged.
#
#   factory-merge-gate.sh <pr> --expect-head <sha> [--check-only]
#
# --check-only runs steps 1 to 4 and stops: exit 0 means the PR is merge-ready and carries the
# factory/gate status, and nothing is merged or marked ready. Used when the config sets "auto_merge": false.
#
# 1. Takes the merge lock, so merges happen one at a time. A lock whose gate process is gone
#    (killed mid-run) is taken over.
# 2. Checks the PR is open, targets the configured base, and its head is still <sha>
#    (the commit the reviewer approved).
# 3. Merges <sha> onto the latest origin/<base> in a scratch worktree, runs setup_command if set,
#    then every verify_command there. Nothing merges unless all of them pass.
# 4. Posts a `factory/gate` success status on <sha>. Make it a required check in branch
#    protection, and GitHub refuses any merge that skipped the gate.
# 5. Merges on GitHub pinned to <sha> (--match-head-commit), then deletes the remote branch.
#
# Exit codes: 0 merged · 2 usage · 3 PR state/head mismatch · 4 merge conflict with base
#             5 verify_commands failed · 6 lock timeout · 7 GitHub merge refused
set -euo pipefail
. "$(dirname "$0")/factory-lib.sh"

usage() { sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
check_only=0
if [ $# -eq 4 ] && [ "$4" = "--check-only" ]; then check_only=1; set -- "$1" "$2" "$3"; fi
[ $# -eq 3 ] && [ "$2" = "--expect-head" ] || usage
pr=$1 expect=$3
base=$(cfg .base)
method=$(jq -r '.merge_method // "squash"' "$FACTORY_CONFIG")
n_verify=$(jq '.verify_commands | length' "$FACTORY_CONFIG")
[ "$n_verify" -gt 0 ] || die "verify_commands is empty: the gate will not merge without checks"

mkdir -p "$FACTORY_STATE"
lock="$FACTORY_STATE/merge.lock"
gate="$FACTORY_ROOT/.claude/worktrees/gate-$pr"
log="$FACTORY_STATE/gate-$pr.log"

waited=0
until mkdir "$lock" 2>/dev/null; do
  holder=$(cat "$lock/pid" 2>/dev/null || true)
  if [ -n "$holder" ] && ! kill -0 "$holder" 2>/dev/null; then
    echo "⚠️  taking over merge lock from dead gate (pid $holder)" >&2
    rm -rf "$lock"; continue
  fi
  [ "$waited" -lt "${FACTORY_LOCK_TIMEOUT:-600}" ] || { echo "⛔ merge lock busy for ${waited}s" >&2; exit 6; }
  sleep 5; waited=$((waited + 5))
done
cleanup() {
  [ -d "$gate" ] && git -C "$FACTORY_ROOT" worktree remove --force "$gate" 2>/dev/null
  rm -rf "$lock"
}
trap cleanup EXIT
echo $$ >"$lock/pid"

meta=$(gh pr view "$pr" --repo "$(cfg .repo)" --json state,headRefOid,headRefName,baseRefName,isDraft)
state=$(jq -r .state <<<"$meta"); head=$(jq -r .headRefOid <<<"$meta")
pr_base=$(jq -r .baseRefName <<<"$meta"); branch=$(jq -r .headRefName <<<"$meta")
[ "$state" = OPEN ] || { echo "⛔ PR #$pr is $state" >&2; exit 3; }
[ "$pr_base" = "$base" ] || { echo "⛔ PR #$pr targets $pr_base, not $base" >&2; exit 3; }
[ "$head" = "$expect" ] || { echo "⛔ PR #$pr head moved: reviewed $expect, now $head. Review again." >&2; exit 3; }

git -C "$FACTORY_ROOT" fetch -q origin "$base" "pull/$pr/head"
git -C "$FACTORY_ROOT" worktree add -q --detach "$gate" "origin/$base"
if ! git -C "$gate" -c user.name=factory -c user.email=factory@localhost \
     merge -q --no-edit "$expect" >"$log" 2>&1; then
  echo "⛔ #$pr conflicts with latest $base. Rebase the branch, then QA and review again. Log: $log" >&2
  exit 4
fi

if ! run_setup "$gate" >>"$log" 2>&1; then
  echo "⛔ setup_command failed on $base + #$pr" >&2
  tail -n 40 "$log" >&2
  exit 5
fi

echo "🔍 running $n_verify verify command(s) on $base + #$pr"
i=0
while [ "$i" -lt "$n_verify" ]; do
  c=$(jq -r ".verify_commands[$i]" "$FACTORY_CONFIG")
  echo "\$ $c" >>"$log"
  if ! (cd "$gate" && bash -c "$c") >>"$log" 2>&1; then
    echo "⛔ verify failed: $c" >&2
    tail -n 40 "$log" >&2
    exit 5
  fi
  echo "   ✅ $c"; i=$((i + 1))
done

if ! gh api -X POST "repos/$(cfg .repo)/statuses/$expect" -f state=success -f context=factory/gate \
     -f description="verify_commands pass on latest $base + PR" >/dev/null 2>>"$log"; then
  echo "⚠️  could not post the factory/gate status; a branch rule that requires it will refuse the merge" >&2
fi

if [ "$check_only" = 1 ]; then
  echo "✅ #$pr is merge-ready at ${expect:0:12}: checks pass on latest $base + PR (not merged: --check-only)"
  exit 0
fi
if [ "$(jq -r .isDraft <<<"$meta")" = true ]; then gh pr ready "$pr" --repo "$(cfg .repo)" >/dev/null; fi
if ! gh pr merge "$pr" --repo "$(cfg .repo)" "--$method" --match-head-commit "$expect" >>"$log" 2>&1; then
  echo "⛔ GitHub refused the merge (branch protection or a new push). Log: $log" >&2
  exit 7
fi
gh api -X DELETE "repos/$(cfg .repo)/git/refs/heads/$branch" >/dev/null 2>&1 || true
echo "✅ merged #$pr at ${expect:0:12} into $base"
