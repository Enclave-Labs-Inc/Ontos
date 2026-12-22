#!/usr/bin/env bash
# Local claims so two lanes never work the same card at once.
#
#   factory-claim.sh take <issue> <lane>   exit 0 = claimed, exit 1 = already held
#   factory-claim.sh release <issue>
#   factory-claim.sh list                  JSON array of live claims
#   factory-claim.sh reap [hours]          drop claims older than N hours (default 4)
#   factory-claim.sh lock                  become this repo's one orchestrator; exit 1 if a live
#                                          run holds it. Claims whose owner process is gone are
#                                          released and printed as JSON so the caller can comment.
#   factory-claim.sh unlock
#
# A claim is a directory made with mkdir, which is atomic on a local disk. The owner is the
# session process (owner_pid in factory-lib.sh).
set -euo pipefail
. "$(dirname "$0")/factory-lib.sh"

DIR="$FACTORY_STATE/claims"
mkdir -p "$DIR"

cmd=${1:-}; shift || true
case "$cmd" in
  take)
    [ $# -eq 2 ] || die "usage: take <issue> <lane>"
    if mkdir "$DIR/$1" 2>/dev/null; then
      jq -n --argjson n "$1" --arg lane "$2" --argjson at "$(date +%s)" --argjson pid "$(owner_pid)" \
        '{issue:$n, lane:$lane, at:$at, owner:$pid}' >"$DIR/$1/claim.json"
      echo "claimed #$1 for $2"
    else
      echo "#$1 already claimed: $(cat "$DIR/$1/claim.json" 2>/dev/null)" >&2; exit 1
    fi ;;
  release)
    [ $# -eq 1 ] || die "usage: release <issue>"
    rm -rf "${DIR:?}/$1"; echo "released #$1" ;;
  list)
    find "$DIR" -name claim.json -print0 | xargs -0 cat 2>/dev/null | jq -s . ;;
  reap)
    cutoff=$(( $(date +%s) - ${1:-4} * 3600 ))
    for f in "$DIR"/*/claim.json; do
      [ -f "$f" ] || continue
      if [ "$(jq -r .at "$f")" -lt "$cutoff" ]; then
        echo "reaped stale claim $(jq -c . "$f")"; rm -rf "$(dirname "$f")"
      fi
    done ;;
  lock)
    me=$(owner_pid) lockf="$FACTORY_STATE/orchestrator.json"
    if [ -f "$lockf" ]; then
      prev=$(jq -r .owner "$lockf")
      if [ "$prev" != "$me" ] && kill -0 "$prev" 2>/dev/null; then
        echo "⛔ another factory run is live (pid $prev since $(jq -r .at "$lockf"))" >&2; exit 1
      fi
    fi
    orphans="[]"
    for f in "$DIR"/*/claim.json; do
      [ -f "$f" ] || continue
      owner=$(jq -r '.owner // 0' "$f")
      # owner 0/1 or missing: a claim from before owners were recorded, or garbage. Treat as dead.
      if [ "$owner" != "$me" ] && { [ "$owner" -le 1 ] 2>/dev/null || ! kill -0 "$owner" 2>/dev/null; }; then
        orphans=$(jq -c --slurpfile c "$f" '. + $c' <<<"$orphans"); rm -rf "$(dirname "$f")"
      fi
    done
    jq -n --argjson pid "$me" --argjson at "$(date +%s)" '{owner:$pid, at:$at}' >"$lockf"
    jq -c . <<<"$orphans" ;;
  unlock)
    rm -f "$FACTORY_STATE/orchestrator.json"; echo "unlocked" ;;
  *) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 64 ;;
esac
