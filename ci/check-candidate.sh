#!/usr/bin/env bash
set -euo pipefail

if [[ $# -eq 1 && "$1" == --help ]]; then
  echo 'Usage: ci/check-candidate.sh PROJECT PRODUCTION_PROFILE'
  exit 0
fi
if [[ $# -ne 2 ]]; then
  echo 'Usage: ci/check-candidate.sh PROJECT PRODUCTION_PROFILE' >&2
  exit 2
fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
apploop="${APPLOOP_BIN:-$root/bin/apploop}"
project="$1"
commit="$(/usr/bin/git -C "$project" rev-parse --verify HEAD)"
plan="$("$apploop" --json --project "$project" delivery plan --profile "$2" --commit "$commit")" || {
  status=$?
  printf '%s\n' "$plan"
  exit "$status"
}
delivery_id="$(python3 -c '
import json
import sys

plan = json.load(sys.stdin)
if plan.get("mode") != "production":
    sys.exit("Expected a production delivery plan")
print(plan["deliveryId"])
' <<< "$plan")"
"$apploop" --json --project "$project" delivery verify --delivery-id "$delivery_id"
