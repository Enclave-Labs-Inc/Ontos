#!/usr/bin/env bash
# Red-green proof: do the PR's tests catch the change?
#
#   factory-redgreen.sh <issue> [--expect red|green]
#
# Takes the test files the branch changed (config test_globs) and runs test_command:
#   sanity = merge-base with origin/<base> as is; must PASS, or a red base proves nothing
#   base   = merge-base with origin/<base>, plus only those test files
#   head   = the branch as it is
# --expect red   (default; bug and feature cards): base must FAIL, head must PASS.
#                Proves the new tests would have caught the bug / missing behaviour.
# --expect green (refactor cards): base and head must both PASS.
#                Proves the tests pin behaviour the refactor kept.
# The base worktree is fresh, so config setup_command (e.g. `npm ci`) runs there first.
#
# Prints one JSON object. Exit 0 = proof holds, 1 = it does not, 2 = usage.
set -euo pipefail
. "$(dirname "$0")/factory-lib.sh"

[ $# -ge 1 ] || { sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 2; }
n=$1 expect=red
[ "${2:-}" = "--expect" ] && expect=${3:-red}
case "$expect" in red|green) ;; *) die "--expect must be red or green" ;; esac

head_wt="$FACTORY_ROOT/.claude/worktrees/issue-$n"
[ -d "$head_wt" ] || die "no worktree for #$n (factory-worktree.sh ensure $n)"
base=$(cfg .base)
test_cmd=$(jq -r '.test_command // .verify_commands[-1]' "$FACTORY_CONFIG")
globs=$(jq -r '(.test_globs // ["tests/*","test/*","*_test.*","*.test.*","*.spec.*","test_*"]) | .[]' "$FACTORY_CONFIG")

git -C "$head_wt" fetch -q origin "$base"
mb=$(git -C "$head_wt" merge-base HEAD "origin/$base")
tests=()
while IFS= read -r f; do
  [ -n "$f" ] || continue
  while IFS= read -r g; do
    # shellcheck disable=SC2254
    case "$f" in $g|*/$g) tests+=("$f"); break ;; esac
  done <<<"$globs"
done < <(git -C "$head_wt" diff --name-only --diff-filter=AM "$mb" HEAD)

result() {
  jq -nc --arg verdict "$1" --arg why "$2" --arg expect "$expect" --arg cmd "$test_cmd" \
    --argjson base_exit "${3:-null}" --argjson head_exit "${4:-null}" \
    --arg base_tail "${5:-}" --arg head_tail "${6:-}" \
    --argjson tests "$(printf '%s\n' "${tests[@]+"${tests[@]}"}" | jq -R . | jq -sc 'map(select(length>0))')" \
    '{verdict:$verdict, why:$why, expect:$expect, test_command:$cmd, tests:$tests,
      base_exit:$base_exit, head_exit:$head_exit, base_tail:$base_tail, head_tail:$head_tail}'
  [ "$1" = PASS ]
}

if [ ${#tests[@]} -eq 0 ]; then
  result FAIL "the branch changes no test files, so nothing proves the change" || exit 1
fi

rg="$FACTORY_ROOT/.claude/worktrees/rg-$n"
git -C "$FACTORY_ROOT" worktree remove --force "$rg" 2>/dev/null || true
trap 'git -C "$FACTORY_ROOT" worktree remove --force "$rg" 2>/dev/null || true' EXIT
git -C "$FACTORY_ROOT" worktree add -q --detach "$rg" "$mb"

set +e
setup_out=$(run_setup "$rg" 2>&1); setup_exit=$?
set -e
if [ "$setup_exit" -ne 0 ]; then
  result FAIL "setup_command failed in the base worktree, so base could not be judged" \
    "$setup_exit" null "$(tail -n 15 <<<"$setup_out")" || exit 1
fi

# Base must pass its own tests before the new ones go in. Otherwise a red run may only show a
# broken environment (missing deps, command not found), not a test that catches the change.
set +e
sanity_out=$(cd "$rg" && bash -c "$test_cmd" 2>&1); sanity_exit=$?
set -e
if [ "$sanity_exit" -ne 0 ]; then
  result FAIL "base fails its own tests before the new tests are added: the environment or base is broken, so red proves nothing (set setup_command if the worktree needs deps)" \
    "$sanity_exit" null "$(tail -n 15 <<<"$sanity_out")" || exit 1
fi

git -C "$rg" checkout -q "$(git -C "$head_wt" rev-parse HEAD)" -- "${tests[@]}"

set +e
base_out=$(cd "$rg" && bash -c "$test_cmd" 2>&1); base_exit=$?
head_out=$(cd "$head_wt" && bash -c "$test_cmd" 2>&1); head_exit=$?
set -e
bt=$(tail -n 15 <<<"$base_out"); ht=$(tail -n 15 <<<"$head_out")

if [ "$head_exit" -ne 0 ]; then
  result FAIL "tests fail at head" "$base_exit" "$head_exit" "$bt" "$ht" || exit 1
elif [ "$expect" = red ] && [ "$base_exit" -eq 0 ]; then
  result FAIL "new tests also pass on base: they do not catch the change" "$base_exit" "$head_exit" "$bt" "$ht" || exit 1
elif [ "$expect" = green ] && [ "$base_exit" -ne 0 ]; then
  result FAIL "tests fail on base: a refactor's tests must pin existing behaviour" "$base_exit" "$head_exit" "$bt" "$ht" || exit 1
else
  why=$([ "$expect" = red ] && echo "fail on base, pass at head" || echo "pass on base and head")
  result PASS "$why" "$base_exit" "$head_exit" "$bt" "$ht"
fi
