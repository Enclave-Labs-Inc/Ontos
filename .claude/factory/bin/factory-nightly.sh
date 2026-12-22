#!/usr/bin/env bash
# One unattended `/factory run`: what launchd starts (factory-schedule.sh), or run it by hand.
#
#   factory-nightly.sh
#
# Pulls the base branch into the main checkout when it is on that branch and clean, keeps the Mac
# awake for the run, logs to .factory/logs/run-<time>.log and ends with a macOS notification.
# FACTORY_PERMISSION_MODE picks the headless permission mode (default auto); the guard hook runs
# in every mode.
set -uo pipefail
cd "$(dirname "$0")" || exit 1
. ./factory-lib.sh
cd "$FACTORY_ROOT" || exit 1

logs="$FACTORY_ROOT/.factory/logs"
mkdir -p "$logs"
log="$logs/run-$(date +%Y%m%d-%H%M%S).log"
exec >>"$log" 2>&1

echo "🌙 factory run start $(date)"
base=$(cfg .base)
branch=$(git branch --show-current)
if [ "$branch" = "$base" ] && [ -z "$(git status --porcelain --untracked-files=no)" ]; then
  git pull -q --ff-only origin "$base" || echo "⚠️  pull failed; running on the checkout as it is"
else
  echo "⚠️  main checkout is on '$branch' or has local changes: not pulling (preflight decides)"
fi

caffeinate -i claude -p "/factory run" --permission-mode "${FACTORY_PERMISSION_MODE:-auto}"
code=$?
echo "🏁 claude exit $code at $(date)"

# The run's last line is its own report (🏁 idle / ⛔ stopped); surface it without opening the log.
summary=$(grep -E '^(🏁|⛔)' "$log" | grep -v '^🏁 claude exit' | tail -1 | tr -d '"\\')
osascript -e "display notification \"${summary:-no report, see $log}\" with title \"factory · $(basename "$FACTORY_ROOT")\"" \
  >/dev/null 2>&1 || true

find "$logs" -name 'run-*.log' -mtime +14 -delete
exit "$code"
