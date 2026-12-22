#!/usr/bin/env bash
# Read and move cards on the GitHub Project board.
#
#   factory-board.sh items [Status]      JSON array: [{number,title,status,labels,item_id,state}]
#   factory-board.sh move <issue> <Status>
#   factory-board.sh add <issue> [Status]   add an issue to the board (default Backlog)
#
# Statuses: Backlog Ready Building QA Review Blocked Done
set -euo pipefail
. "$(dirname "$0")/factory-lib.sh"

PROJECT_ID=$(cfg .project.id)
FIELD_ID=$(cfg .project.status_field_id)
REPO=$(cfg .repo)

option_id() {
  jq -er --arg s "$1" '.project.options[$s] // empty' "$FACTORY_CONFIG" \
    || die "unknown status '$1' (expected: $(jq -r '.project.options | keys_unsorted | join(" ")' "$FACTORY_CONFIG"))"
}

items() {
  local status=${1:-} cursor="" out="[]" page
  local q='query($id:ID!,$after:String){node(id:$id){... on ProjectV2{items(first:100,after:$after){
    pageInfo{hasNextPage endCursor}
    nodes{id fieldValueByName(name:"Status"){... on ProjectV2ItemFieldSingleSelectValue{name}}
      content{... on Issue{number title state repository{nameWithOwner} labels(first:20){nodes{name}}}}}}}}}'
  while :; do
    if [ -n "$cursor" ]; then
      page=$(gh api graphql -f query="$q" -f id="$PROJECT_ID" -f after="$cursor")
    else
      page=$(gh api graphql -f query="$q" -f id="$PROJECT_ID")
    fi
    out=$(jq -c --argjson acc "$out" --arg repo "$REPO" '$acc + [
      .data.node.items.nodes[]
      | select(.content.number != null and .content.repository.nameWithOwner == $repo)
      | {number: .content.number, title: .content.title, state: .content.state,
         status: (.fieldValueByName.name // "Backlog"),
         labels: [.content.labels.nodes[].name], item_id: .id}]' <<<"$page")
    [ "$(jq -r .data.node.items.pageInfo.hasNextPage <<<"$page")" = true ] || break
    cursor=$(jq -r .data.node.items.pageInfo.endCursor <<<"$page")
  done
  if [ -n "$status" ]; then jq --arg s "$status" '[.[] | select(.status == $s)]' <<<"$out"
  else jq . <<<"$out"; fi
}

item_id_for() {
  local owner=${REPO%%/*} name=${REPO#*/}
  gh api graphql -f query='query($o:String!,$n:String!,$num:Int!){repository(owner:$o,name:$n){
      issue(number:$num){projectItems(first:20){nodes{id project{id}}}}}}' \
    -f o="$owner" -f n="$name" -F num="$1" \
  | jq -er --arg p "$PROJECT_ID" '.data.repository.issue.projectItems.nodes[] | select(.project.id == $p) | .id' \
  | head -1
}

set_status() {
  gh project item-edit --id "$1" --project-id "$PROJECT_ID" --field-id "$FIELD_ID" \
    --single-select-option-id "$(option_id "$2")" >/dev/null
}

cmd=${1:-}; shift || true
case "$cmd" in
  items) items "${1:-}" ;;
  move)
    [ $# -eq 2 ] || die "usage: move <issue> <Status>"
    option_id "$2" >/dev/null
    id=$(item_id_for "$1") || die "issue #$1 is not on the board (use: add $1)"
    set_status "$id" "$2"
    echo "#$1 → $2" ;;
  add)
    [ $# -ge 1 ] || die "usage: add <issue> [Status]"
    id=$(gh project item-add "$(cfg .project.number)" --owner "$(cfg .project.owner)" \
      --url "https://github.com/$REPO/issues/$1" --format json | jq -r .id)
    set_status "$id" "${2:-Backlog}"
    echo "#$1 added → ${2:-Backlog}" ;;
  *) sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'; exit 64 ;;
esac
