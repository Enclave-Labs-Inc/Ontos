#!/usr/bin/env bash
# Checks that must pass before /factory run claims anything. Prints one line per check.
# Exit 0 = all green, 1 = at least one failure.
set -uo pipefail
. "$(dirname "$0")/factory-lib.sh"

fail=0
ok()  { echo "✅ $*"; }
bad() { echo "❌ $*"; fail=1; }

for t in gh jq git python3; do
  command -v "$t" >/dev/null && ok "$t found" || bad "$t missing"
done

scopes=$(gh auth status 2>&1 | grep -i 'token scopes' || true)
case "$scopes" in
  *"'project'"*) ok "gh token has project scope" ;;
  *) bad "gh token lacks project scope: gh auth refresh -s project,read:project" ;;
esac

if python3 "$(dirname "$0")/factory-setup.py" validate --config "$FACTORY_CONFIG" >/dev/null 2>&1; then
  ok "config valid ($FACTORY_CONFIG)"
else
  bad "config invalid: python3 $(dirname "$0")/factory-setup.py validate"
fi

dirty=$(git -C "$FACTORY_ROOT" status --porcelain --untracked-files=no)
[ -z "$dirty" ] && ok "main checkout clean" || bad "main checkout has uncommitted changes"

left=$(gh api rate_limit --jq .resources.graphql.remaining 2>/dev/null || echo 0)
[ "$left" -ge 300 ] && ok "GraphQL quota $left/5000" || bad "GraphQL quota low ($left); wait for reset"

exit $fail
