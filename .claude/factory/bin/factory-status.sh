#!/usr/bin/env bash
# Read-only snapshot: card counts per column, live claims, worktrees.
set -euo pipefail
. "$(dirname "$0")/factory-lib.sh"
bin=$(dirname "$0")

echo "🏭 $(cfg .repo) · board #$(cfg .project.number) · base $(cfg .base)"
"$bin/factory-board.sh" items | jq -r '
  (["Backlog","Ready","Building","QA","Review","Blocked","Done"]) as $cols
  | group_by(.status) | map({key: .[0].status, value: .}) | from_entries as $g
  | $cols[] | "  \(.)\t\(($g[.] // []) | length)\t\(($g[.] // []) | map("#\(.number)") | .[:8] | join(" "))"'
echo "🔒 claims: $("$bin/factory-claim.sh" list | jq -r 'if length == 0 then "none" else map("#\(.issue) \(.lane)") | join(", ") end')"
wt=$(ls "$FACTORY_ROOT/.claude/worktrees" 2>/dev/null | tr '\n' ' ' || true)
echo "🌳 worktrees: ${wt:-none}"
