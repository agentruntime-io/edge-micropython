#!/usr/bin/env bash
# Runs the conformance server from an edge-arduino checkout (conformance/, Go) against this library on the MicroPython
# unix port: no hardware needed.
#   scripts/run-conformance.sh                    # the checklist, once per codec (JSON v2, then compact)
#   COMPACT=1 scripts/run-conformance.sh          # the codec checks C1-C11 (server -compact), once per codec
#   RELIABILITY=1 scripts/run-conformance.sh      # the reliability checks RC1-RC10, once per codec
#   CODEC=json scripts/run-conformance.sh         # one codec only (json or compact; default both)
#   scripts/run-conformance.sh -soak 1h           # extra flags go to the server (the full run before a release)
# A server with -client (edge-arduino with the compact codec checks) starts the client itself for every pass, adding
# --codec and the pass's flags (--compact-checks, --profile N, --max-rx N, --reliability --store DIR), and starts it
# again after every exit other than 0, like a board booting. With an older server (no -client) the script starts the
# client itself, in JSON: the checklist, or RELIABILITY=1 (tests/reliability_client.py --store build/rel-store).
# Settings (environment):
#   EDGE_ARDUINO     edge-arduino checkout (default: ../edge-arduino; clone https://github.com/agentruntime-io/edge-arduino)
#   CONFORMANCE_BIN  a prebuilt conformance server binary instead (then Go is not needed)
#   MICROPYTHON      the MicroPython unix port binary (default: micropython on PATH); set to python3 to test on CPython
#   PORT             listen port (default 8787)
#   TLS=1            run over wss:// with a throwaway certificate for localhost (needs openssl)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
EDGE_ARDUINO="${EDGE_ARDUINO:-$ROOT/../edge-arduino}"
MICROPYTHON="${MICROPYTHON:-micropython}"
PORT="${PORT:-8787}"
mkdir -p "$ROOT/build"

SERVER="${CONFORMANCE_BIN:-}"
if [ -z "$SERVER" ]; then
  [ -d "$EDGE_ARDUINO/conformance" ] || { echo "no conformance server: set EDGE_ARDUINO or CONFORMANCE_BIN"; exit 2; }
  SERVER="$ROOT/build/edge-conformance"
  (cd "$EDGE_ARDUINO/conformance" && go build -o "$SERVER" .)
fi

SERVER_TLS=()
CLIENT_ARGS=(--port "$PORT")
if [ "${TLS:-0}" = 1 ]; then
  openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=localhost" -addext "subjectAltName=DNS:localhost" \
    -keyout "$ROOT/build/localhost.key" -out "$ROOT/build/localhost.pem" 2>/dev/null
  SERVER_TLS=(-tls-cert "$ROOT/build/localhost.pem" -tls-key "$ROOT/build/localhost.key")
  CLIENT_ARGS+=(--host localhost --tls-ca "$ROOT/build/localhost.pem")
fi

SERVER_ARGS=(-quick -addr "127.0.0.1:$PORT")
[ -n "${RELIABILITY:-}" ] && SERVER_ARGS+=(-reliability)
[ -n "${COMPACT:-}" ] && SERVER_ARGS+=(-compact)

HELP="$("$SERVER" -h 2>&1 || true)"
if [[ "$HELP" == *"-client"* ]]; then
  # The server starts the client (one command line, split on spaces) for every pass. The reliability device keeps
  # its store where the server says; tests/conformance_client.py runs tests/reliability_client.py for --reliability.
  CODEC="${CODEC:-both}"
  SERVER_ARGS+=(-codec "$CODEC")
  : > "$ROOT/build/client.log"
  set +e
  (cd "$ROOT" && "$SERVER" "${SERVER_ARGS[@]}" "${SERVER_TLS[@]}" \
    -client "$MICROPYTHON tests/conformance_client.py ${CLIENT_ARGS[*]} --seconds 3000" \
    -client-log "$ROOT/build/client.log" "$@") > "$ROOT/build/conformance.log" 2>&1
  CODE=$?
  set -e
  pkill -f "tests/conformance_client.py" 2>/dev/null || true
  pkill -f "tests/reliability_client.py" 2>/dev/null || true
  cat "$ROOT/build/conformance.log"
  echo "(client log: build/client.log)"
  exit $CODE
fi

# An older server: start the client here (JSON only).
"$SERVER" "${SERVER_ARGS[@]}" "${SERVER_TLS[@]}" "$@" > "$ROOT/build/conformance.log" 2>&1 &
SRV=$!
sleep 1
if [ -n "${RELIABILITY:-}" ]; then
  # A fresh board: empty store and test state. The client exits 137 at a crash fault (killed), 3 on "restart", 4
  # after a factory reset; the loop starts it again until it exits 0 (close revoked or the time limit).
  rm -rf "$ROOT/build/rel-store" "$ROOT/build/rel-store.state"
  ( set +e; cd "$ROOT"; : > build/client.log
    while true; do
      "$MICROPYTHON" tests/reliability_client.py "${CLIENT_ARGS[@]}" --store build/rel-store --seconds 3000 >> build/client.log 2>&1
      code=$?
      echo "[runner] client exited $code" >> build/client.log
      [ $code -eq 0 ] && break
      kill -0 $SRV 2>/dev/null || break
    done ) &
  CLIENT=$!
else
  (cd "$ROOT" && exec "$MICROPYTHON" tests/conformance_client.py "${CLIENT_ARGS[@]}") > "$ROOT/build/client.log" 2>&1 &
  CLIENT=$!
fi
set +e
wait $SRV
CODE=$?
kill $CLIENT 2>/dev/null
pkill -f "tests/reliability_client.py" 2>/dev/null || true
wait $CLIENT 2>/dev/null
set -e
cat "$ROOT/build/conformance.log"
echo "(client log: build/client.log)"
exit $CODE
