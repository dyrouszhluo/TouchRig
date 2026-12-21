#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."
export PYTHONDONTWRITEBYTECODE=1
unset APPLOOP_P06_LIVE_SIM
python3 -m unittest discover -s labs/conditional/tests
python3 labs/control/test_control.py
python3 -m unittest discover -s labs/photos
swift test --package-path labs/audio -j 2
swift test --package-path labs/frames -j 2
