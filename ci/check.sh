#!/usr/bin/env bash
set -u -C

usage() {
  cat <<'EOF'
Usage: ci/check.sh [OPTIONS] [OUTPUT_DIR] [SCENARIO...]

Run AppLoop local CI checks (doctor + scenarios) without cloud upload.

Options:
  --project PATH    Project path passed to bin/apploop --project
  --variant NAME    Scenario variant (fixed|buggy)
  --apploop PATH    Path to apploop CLI (default: <repo>/bin/apploop, or $APPLOOP_BIN)
  -h, --help        Show this help message

Arguments:
  OUTPUT_DIR        Output directory (default: ./ci-out)
  SCENARIO...       Default: ios-smoke with --project or APPLOOP_PROJECT
                    Without a project: run the bundled scan-login, scan-success, and scan-blank demos
                    Tip: pass "offline-check" for lightweight simulator-free acceptance.
EOF
}

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
APPLOOP_BIN="${APPLOOP_BIN:-$REPO_ROOT/bin/apploop}"
PROJECT="${APPLOOP_PROJECT:-}"
VARIANT="${APPLOOP_VARIANT:-}"

POSITIONAL=()
while [ "$#" -gt 0 ]; do
  case "$1" in
    --project)
      if [ "$#" -lt 2 ] || [[ ! "$2" || "$2" == -* ]]; then
        echo "error: --project requires a path" >&2
        exit 2
      fi
      PROJECT="$2"
      shift 2
      ;;
    --variant)
      if [ "$#" -lt 2 ] || [[ ! "$2" || "$2" == -* ]]; then
        echo "error: --variant requires a value" >&2
        exit 2
      fi
      VARIANT="$2"
      shift 2
      ;;
    --apploop)
      if [ "$#" -lt 2 ] || [[ ! "$2" || "$2" == -* ]]; then
        echo "error: --apploop requires a path" >&2
        exit 2
      fi
      APPLOOP_BIN="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    --)
      shift
      while [ "$#" -gt 0 ]; do
        POSITIONAL+=("$1")
        shift
      done
      ;;
    -*)
      echo "error: unknown option: $1" >&2
      exit 2
      ;;
    *)
      POSITIONAL+=("$1")
      shift
      ;;
  esac
done

OUT_DIR="./ci-out"
if [ "${#POSITIONAL[@]}" -ge 1 ]; then
  OUT_DIR="${POSITIONAL[0]}"
fi

DEMO_ROOT="$REPO_ROOT/examples/scan-login"
EXPLICIT_PROJECT="$PROJECT"
if [ "${#POSITIONAL[@]}" -ge 2 ]; then
  SCENARIOS=("${POSITIONAL[@]:1}")
elif [ -n "$EXPLICIT_PROJECT" ]; then
  SCENARIOS=("ios-smoke")
else
  PROJECT="$DEMO_ROOT"
  SCENARIOS=("scan-login" "scan-success" "scan-blank")
fi

case "$VARIANT" in
  ""|fixed|buggy) ;;
  *) echo "error: --variant must be fixed or buggy" >&2; exit 2 ;;
esac
if [ -n "$PROJECT" ] && [ ! -d "$PROJECT" ]; then
  echo "error: project directory not found: $PROJECT" >&2
  exit 2
fi
if [ ! -f "$APPLOOP_BIN" ] || [ ! -x "$APPLOOP_BIN" ]; then
  echo "error: apploop CLI not found or not executable: $APPLOOP_BIN" >&2
  exit 2
fi

valid_scenario() {
  local LC_ALL=C
  local slug='^[a-z0-9][a-z0-9_-]{0,63}$'
  [[ "$1" =~ $slug ]]
}

SEEN=" "
for SCENARIO in "${SCENARIOS[@]}"; do
  if ! valid_scenario "$SCENARIO"; then
    echo "error: invalid scenario name: $SCENARIO" >&2
    exit 2
  fi
  if [[ "$SEEN" == *" $SCENARIO "* ]]; then
    echo "error: duplicate scenario: $SCENARIO" >&2
    exit 2
  fi
  SEEN="$SEEN$SCENARIO "
done

# Strip trailing separators and /., so they cannot hide a symlink.
while [ "$OUT_DIR" != "/" ]; do
  case "$OUT_DIR" in
    */) OUT_DIR="${OUT_DIR%/}" ;;
    */.) OUT_DIR="${OUT_DIR%?}" ;;
    *) break ;;
  esac
done
if [ -z "$OUT_DIR" ] || [ -L "$OUT_DIR" ] || ! mkdir -p -- "$OUT_DIR"; then
  echo "error: cannot create output directory: $OUT_DIR" >&2
  exit 2
fi
if ! (
  shopt -s nullglob dotglob
  entries=("$OUT_DIR"/*)
  [ "${#entries[@]}" -eq 0 ]
); then
  echo "error: output directory must be empty: $OUT_DIR" >&2
  exit 2
fi

run_to_report() (
  report_path="$1"
  shift
  if ! exec 3>"$report_path"; then
    echo "error: cannot create report: $report_path" >&2
    exit 2
  fi
  "$@" >&3 3>&-
)

project_scenario_preflight() {
  python3 -I - "$REPO_ROOT" "$EXPLICIT_PROJECT" "$1" "$DEMO_ROOT" <<'PYTHON'
import json
import sys
from pathlib import Path

repo, project, name, demo = sys.argv[1:]
sys.path.insert(0, repo)
from apploop import scenarios

project = Path(project).resolve()
demo = Path(demo).resolve()
directory = project / ".apploop" / "scenarios"
config = directory / f"{name}.json"


def reject(message):
    print(json.dumps({"scenario": name, "exitCode": 2,
                      "error": {"code": "CI_PROJECT_SCENARIO", "message": message}}))
    sys.exit(2)


if any(path.is_symlink() for path in (directory.parent, directory, config)):
    reject("Project scan scenarios must use local, non-symlinked definitions.")
if config.exists():
    if not config.is_file():
        reject("Project scan scenario definition must be a file.")
    try:
        target = scenarios.load(project, name)["app"]["path"]
        resolved = (project / target).resolve()
    except (OSError, TypeError, ValueError, RuntimeError):
        reject("Could not validate the project scan scenario definition.")
    if (target == "@sample" or not resolved.is_relative_to(project)
            or (project != demo and resolved.is_relative_to(demo))):
        reject("Project scan scenarios must target the selected project app.")
elif name in {"scan-login", "scan-success", "scan-blank"} and project != demo:
    reject(f"Define .apploop/scenarios/{name}.json to run this scan against the selected project.")
PYTHON
}

run_scenario() {
  scenario="$1"
  shift
  if [ -n "$EXPLICIT_PROJECT" ] && ! project_scenario_preflight "$scenario"; then
    echo "error: project scenario preflight failed: $scenario" >&2
    return 2
  fi
  "$APPLOOP_BIN" "$@"
}

COMMON_ARGS=("--json")
if [ -n "$PROJECT" ]; then
  COMMON_ARGS+=("--project" "$PROJECT")
fi

if [ -z "$EXPLICIT_PROJECT" ]; then
  if [ "$PROJECT" = "$DEMO_ROOT" ]; then
    echo "[ci] running the bundled scan demo"
  else
    echo "[ci] no explicit project selected; built-in scan names may use the bundled demo"
  fi
fi

echo "[ci] doctor -> $OUT_DIR/doctor.json"
run_to_report "$OUT_DIR/doctor.json" "$APPLOOP_BIN" "${COMMON_ARGS[@]}" doctor
DOCTOR_RC=$?
echo "[ci] doctor exit=$DOCTOR_RC"
if [ "$DOCTOR_RC" -ne 0 ]; then
  exit "$DOCTOR_RC"
fi

OVERALL_RC=0
for SCENARIO in "${SCENARIOS[@]}"; do
  SCENARIO_DIR="$OUT_DIR/$SCENARIO"
  EXPORT_DIR="$SCENARIO_DIR/export"
  JUNIT_PATH="$SCENARIO_DIR/junit.xml"
  JSON_PATH="$SCENARIO_DIR/report.json"

  RUN_ARGS=("${COMMON_ARGS[@]}" "scenario" "run" "$SCENARIO" "--junit" "$JUNIT_PATH" "--export" "$EXPORT_DIR")
  if [ -n "$VARIANT" ]; then
    RUN_ARGS+=("--variant" "$VARIANT")
  fi

  echo "[ci] scenario $SCENARIO -> $SCENARIO_DIR"
  if mkdir -- "$SCENARIO_DIR" && mkdir -- "$EXPORT_DIR"; then
    run_to_report "$JSON_PATH" run_scenario "$SCENARIO" "${RUN_ARGS[@]}"
    RC=$?
  else
    echo "error: cannot create scenario output directory: $SCENARIO_DIR" >&2
    RC=2
  fi
  echo "[ci] scenario $SCENARIO exit=$RC"

  if [ "$RC" -ne 0 ] && [ "$OVERALL_RC" -eq 0 ]; then
    OVERALL_RC=$RC
  fi
done

exit "$OVERALL_RC"
