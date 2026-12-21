#!/usr/bin/env bash
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
request_id="$(python3 -c 'import uuid; print(uuid.uuid4().hex)')"
command=("$root/bin/apploop" --json journey run --bundled --name runtime-login --request-id "$request_id")
if [[ -n "${APPLOOP_JOURNEY_EVIDENCE:-}" ]]; then
  "${command[@]}" "$@" | tee "$APPLOOP_JOURNEY_EVIDENCE"
else
  "${command[@]}" "$@"
fi
