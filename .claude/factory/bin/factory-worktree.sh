#!/usr/bin/env bash
# One worktree per issue, shared by every lane that works it.
#
#   factory-worktree.sh ensure <issue>   print the worktree path, creating it if needed
#   factory-worktree.sh remove <issue>   remove the worktree and the local branch
#
# Path: <root>/.claude/worktrees/issue-<n>. Branch: factory/issue-<n>.
# A new branch starts from origin/<base>; an existing remote branch is checked out as is.
# A new worktree runs config setup_command (deps, build) before its path is printed.
set -euo pipefail
. "$(dirname "$0")/factory-lib.sh"

[ $# -eq 2 ] || { sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 64; }
n=$2
path="$FACTORY_ROOT/.claude/worktrees/issue-$n"
branch="factory/issue-$n"
base=$(cfg .base)
git() { command git -C "$FACTORY_ROOT" "$@"; }

case "$1" in
  ensure)
    if [ -d "$path" ]; then
      command git -C "$path" fetch -q origin "$branch" 2>/dev/null || true
      echo "$path"; exit 0
    fi
    git fetch -q origin "$base"
    mkdir -p "$(dirname "$path")"
    if git ls-remote --exit-code --heads origin "$branch" >/dev/null 2>&1; then
      git fetch -q origin "$branch"
      git worktree add -q -B "$branch" "$path" "origin/$branch"
      command git -C "$path" branch -q --set-upstream-to="origin/$branch"
    elif git show-ref --verify --quiet "refs/heads/$branch"; then
      git worktree add -q "$path" "$branch"
    else
      git worktree add -q -b "$branch" "$path" "origin/$base"
    fi
    run_setup "$path" >&2 || die "setup_command failed in $path"
    echo "$path" ;;
  remove)
    if [ -d "$path" ]; then git worktree remove --force "$path"; fi
    git worktree prune
    git branch -D "$branch" >/dev/null 2>&1 || true
    echo "removed issue-$n" ;;
  *) die "unknown command: $1" ;;
esac
