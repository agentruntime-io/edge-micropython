#!/usr/bin/env bash
# Unit tests of the protocol core and the WebSocket framing on CPython and on the MicroPython unix port.
#   scripts/run-tests.sh                      # both (skips an interpreter that is not installed)
#   MICROPYTHON=/path/to/micropython scripts/run-tests.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYTHON="${PYTHON:-$(command -v python3 || command -v python || true)}"
MICROPYTHON="${MICROPYTHON:-$(command -v micropython || true)}"
CODE=0
ran=0
if [ -n "$PYTHON" ]; then "$PYTHON" tests/test_core.py || CODE=1; ran=1; fi
if [ -n "$MICROPYTHON" ]; then "$MICROPYTHON" tests/test_core.py || CODE=1; ran=1; fi
[ "$ran" = 1 ] || { echo "neither python3 nor micropython found"; exit 2; }
exit $CODE
