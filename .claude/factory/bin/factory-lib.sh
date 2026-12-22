# Shared helpers for factory scripts. Source it, don't run it.
# Resolves the project root, config path and state dir, and reads config keys with jq.

factory_root() {
  if [ -n "${FACTORY_ROOT:-}" ]; then echo "$FACTORY_ROOT"; return; fi
  # The main checkout, even when called from inside a linked worktree.
  local common
  common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || {
    echo "factory: not inside a git repo" >&2; return 1; }
  dirname "$common"
}

FACTORY_ROOT=$(factory_root) || exit 1
FACTORY_CONFIG=${FACTORY_CONFIG:-"$FACTORY_ROOT/.claude/factory/config.json"}
FACTORY_STATE=${FACTORY_STATE:-"$FACTORY_ROOT/.factory/state"}

die() { echo "factory: $*" >&2; exit 1; }

cfg() {
  [ -f "$FACTORY_CONFIG" ] || die "no config at $FACTORY_CONFIG (run /factory onboard)"
  jq -er "$1" "$FACTORY_CONFIG" 2>/dev/null || die "config key missing: $1"
}

# Prepare a fresh scratch worktree (deps, build) with config setup_command, if one is set.
# A fresh worktree has no gitignored files such as node_modules or .venv.
run_setup() {
  local c
  c=$(jq -r '.setup_command // empty' "$FACTORY_CONFIG")
  [ -n "$c" ] || return 0
  (cd "$1" && bash -c "$c")
}

# PID of the long-lived session that owns this run: the nearest `claude` ancestor process,
# else our parent. Each Bash tool call is a fresh shell, so $$ alone would change every call.
owner_pid() {
  if [ -n "${FACTORY_OWNER_PID:-}" ]; then echo "$FACTORY_OWNER_PID"; return; fi
  local pid=$$ i=0 comm
  while [ "$i" -lt 12 ] && [ "$pid" -gt 1 ]; do
    comm=$(ps -o comm= -p "$pid" 2>/dev/null | sed 's#.*/##')
    case "$comm" in claude|claude-*) echo "$pid"; return ;; esac
    pid=$(ps -o ppid= -p "$pid" 2>/dev/null | tr -d ' ') || break
    [ -n "$pid" ] || break
    i=$((i + 1))
  done
  echo "$PPID"
}
