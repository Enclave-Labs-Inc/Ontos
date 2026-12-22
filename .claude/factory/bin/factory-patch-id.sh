#!/usr/bin/env bash
# Stable id of what a branch changes, so a pure rebase keeps earlier verdicts.
#
#   factory-patch-id.sh <issue>
#
# Prints the git patch-id of the branch's whole diff against its merge base with origin/<base>.
# Same content after a rebase → same id. Any change to the patch → new id.
set -euo pipefail
. "$(dirname "$0")/factory-lib.sh"
[ $# -eq 1 ] || { sed -n '2,7p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
wt="$FACTORY_ROOT/.claude/worktrees/issue-$1"
[ -d "$wt" ] || die "no worktree for #$1"
base=$(cfg .base)
git -C "$wt" fetch -q origin "$base"
mb=$(git -C "$wt" merge-base HEAD "origin/$base")
id=$(git -C "$wt" diff "$mb" HEAD | git patch-id --stable | cut -d' ' -f1)
[ -n "$id" ] || die "#$1 has no changes against $base"
echo "$id"
