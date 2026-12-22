#!/usr/bin/env bash
# Run /factory unattended on this Mac with launchd.
#
#   factory-schedule.sh install [hour ...]   run factory-nightly.sh at these hours (default 23 2 5),
#                                            replacing an earlier schedule
#   factory-schedule.sh status               schedule, last exit code, tail of the newest log
#   factory-schedule.sh kick                 start one run now, through launchd
#   factory-schedule.sh uninstall
#
# launchd runs a slot missed during sleep once the Mac wakes; it never wakes the Mac. To run at
# the hours themselves, keep it awake on power (sudo pmset -c sleep 0) or schedule a wake
# (sudo pmset repeat wakeorpoweron MTWRFSU 22:55:00).
set -euo pipefail
. "$(dirname "$0")/factory-lib.sh"

bin=$(cd "$(dirname "$0")" && pwd)
label="ai.getenclave.$(basename "$FACTORY_ROOT" | tr '[:upper:]' '[:lower:]').factory"
plist="$HOME/Library/LaunchAgents/$label.plist"
domain="gui/$(id -u)"
logs="$FACTORY_ROOT/.factory/logs"

# launchd starts jobs with a bare PATH; pin the directories of the tools a run needs.
tool_path() {
  local dirs="" t d
  for t in claude gh jq git python3 uv caffeinate; do
    d=$(dirname "$(command -v "$t" 2>/dev/null)") || die "$t not found on PATH"
    [ "$d" != "." ] || die "$t not found on PATH"
    case ":$dirs:" in *":$d:"*) ;; *) dirs="${dirs:+$dirs:}$d" ;; esac
  done
  echo "$dirs:/usr/bin:/bin:/usr/sbin:/sbin"
}

cmd=${1:-}; shift || true
case "$cmd" in
  install)
    hours=("$@"); [ ${#hours[@]} -gt 0 ] || hours=(23 2 5)
    slots=""
    for h in "${hours[@]}"; do
      [[ "$h" =~ ^([01]?[0-9]|2[0-3])$ ]] || die "hour must be 0-23, got '$h'"
      slots+="    <dict><key>Hour</key><integer>$h</integer><key>Minute</key><integer>0</integer></dict>"$'\n'
    done
    mkdir -p "$logs" "$(dirname "$plist")"
    cat >"$plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key>
  <array><string>/bin/bash</string><string>$bin/factory-nightly.sh</string></array>
  <key>WorkingDirectory</key><string>$FACTORY_ROOT</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>$(tool_path)</string><key>HOME</key><string>$HOME</string></dict>
  <key>StartCalendarInterval</key>
  <array>
$slots  </array>
  <key>StandardOutPath</key><string>$logs/launchd.log</string>
  <key>StandardErrorPath</key><string>$logs/launchd.log</string>
</dict>
</plist>
EOF
    plutil -lint -s "$plist" || die "generated plist is invalid: $plist"
    launchctl bootout "$domain/$label" 2>/dev/null || true
    launchctl bootstrap "$domain" "$plist"
    echo "✅ $label runs at ${hours[*]}h · logs in $logs"
    echo "   launchd does not wake a sleeping Mac: see the header of $0" ;;
  status)
    if ! launchctl print "$domain/$label" >/dev/null 2>&1; then echo "⏸️  $label not installed"; exit 0; fi
    launchctl print "$domain/$label" | grep -E '^\s+(state|runs|last exit code) =' | head -3 | sed 's/^\s*/   /'
    echo "   hours: $(plutil -extract StartCalendarInterval json -o - "$plist" | jq -r '[.[].Hour] | join(" ")')"
    newest=$(ls -t "$logs"/run-*.log 2>/dev/null | head -1 || true)
    if [ -n "$newest" ]; then echo "📄 $newest"; tail -n 5 "$newest" | sed 's/^/   /'; fi ;;
  kick)
    launchctl kickstart "$domain/$label" && echo "🚀 started $label; follow: tail -f \$(ls -t $logs/run-*.log | head -1)" ;;
  uninstall)
    launchctl bootout "$domain/$label" 2>/dev/null || true
    rm -f "$plist"; echo "removed $label" ;;
  *) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 64 ;;
esac
