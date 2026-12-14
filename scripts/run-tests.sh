#!/usr/bin/env bash
# Unit tests of the protocol core, the journal, the outbox, the WebSocket framing and the compact codec (with the golden
# vectors in tests/vectors/compact_frames.json) on CPython and on the MicroPython unix port.
#   scripts/run-tests.sh                      # both (skips an interpreter that is not installed)
#   MICROPYTHON=/path/to/micropython scripts/run-tests.sh
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
PYTHON="${PYTHON:-$(command -v python3 || command -v python || true)}"
MICROPYTHON="${MICROPYTHON:-$(command -v micropython || true)}"
CODE=0
ran=0
for t in tests/test_codec.py tests/test_compact.py tests/test_core.py tests/test_reliability.py; do
  if [ -n "$PYTHON" ]; then "$PYTHON" "$t" || CODE=1; ran=1; fi
  if [ -n "$MICROPYTHON" ]; then "$MICROPYTHON" "$t" || CODE=1; ran=1; fi
done
[ "$ran" = 1 ] || { echo "neither python3 nor micropython found"; exit 2; }
exit $CODE
