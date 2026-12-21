#!/usr/bin/env sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
umask 077
if [ -n "${1:-}" ]; then
  STATE_FILE=$1
  if [ -e "$STATE_FILE" ] || [ -L "$STATE_FILE" ]; then
    echo "Use a new path for the demo state file." >&2
    exit 2
  fi
  trap 'rm -f -- "$STATE_FILE"' EXIT
else
  STATE_DIR=$(mktemp -d "${TMPDIR:-/tmp}/apploop-control.XXXXXXXX")
  STATE_FILE="$STATE_DIR/state.json"
  trap 'rm -f -- "$STATE_FILE"; rmdir -- "$STATE_DIR"' EXIT
fi

run_control_client() {
  python3 "$SCRIPT_DIR/cli.py" --state-file "$STATE_FILE" "$@"
}

echo "=== describe ==="
run_control_client describe

echo "=== submit slow (async) ==="
SUBMIT_OUT=$(run_control_client submit --request-id req-slow-1 --scenario scan-login-slow --params '{"seed":1}')
echo "${SUBMIT_OUT}"

echo "=== submit duplicate (idempotent) ==="
run_control_client submit --request-id req-slow-1 --scenario scan-login-slow --params '{"seed":1}'

echo "=== submit conflict (expect exit 2) ==="
set +e
run_control_client submit --request-id req-slow-1 --scenario scan-login-slow --params '{"seed":2}'
CONFLICT_RC=$?
set -e
if [ "${CONFLICT_RC}" -ne 2 ]; then
  echo "Expected exit code 2 for conflict, got ${CONFLICT_RC}" >&2
  exit 1
fi

echo "=== cancel r1 ==="
run_control_client cancel --run-id r1 --reason "shell_abort"

echo "=== status after cancel ==="
run_control_client status --run-id r1 --cursor 0

echo "=== report after cancel ==="
run_control_client report --run-id r1

echo "=== artifact after cancel ==="
run_control_client artifact --run-id r1 --artifact-id frame-stats --offset 0 --limit 128
