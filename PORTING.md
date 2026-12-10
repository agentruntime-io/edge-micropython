# Porting notes: the MicroPython client

This library is a port of the protocol core of the [Arduino library](https://github.com/agentruntime-io/edge-arduino)
(`src/edge/EdgeClient.cpp`) to MicroPython. The protocol itself (frames, rules, the capability document and the
conformance checklist) is described in that repository's
[PORTING.md](https://github.com/agentruntime-io/edge-arduino/blob/main/PORTING.md); this file covers what is
specific to this port and the constants both libraries must share.

## Shared constants

Both libraries use these values. A change to one is a change to both, and to the conformance server.

| Constant | Value | Arduino (`EdgeProtocol::`) | MicroPython (`agentruntime_edge.core`) |
|---|---|---|---|
| Protocol version | 1 | `kProtocolVersion` | `PROTOCOL_VERSION` |
| Largest frame, both directions | 64 KB | `kMaxFrameBytes` | `MAX_FRAME_BYTES` |
| Capability document | 128 KB (and the `hello` frame 64 KB) | `kMaxDocumentBytes` | `MAX_DOCUMENT_BYTES` |
| Each JSON Schema | 16 KB | `kMaxSchemaBytes` | `MAX_SCHEMA_BYTES` |
| Resources per endpoint; commands and events per resource | 32; 32; 32 | `kMaxResources`, `kMaxCommands`, `kMaxEvents` | `MAX_RESOURCES`, `MAX_COMMANDS`, `MAX_EVENTS` |
| JSON nesting | 32 levels | `kJsonNestingLimit` | `JSON_NESTING_LIMIT` |
| Command ids remembered per resource (dedup and `welcome.recheck`) | 32 | `kDedupWindow` | `DEDUP_WINDOW` |
| Events | 10 per second, burst 50 (token bucket) | `kEventRatePerSecond`, `kEventBurst` | `EVENT_RATE_PER_SECOND`, `EVENT_BURST` |
| State | at most 1 per second per resource, latest wins, re-sent after each welcome | `kStateIntervalMs` | `STATE_INTERVAL_MS` |
| Backoff | after n failures (n = 0 after a welcome) wait uniform [cap/2, cap], cap = min(60 s, 2^(n+1) s), never under 1 s | `kBackoffMinMs`, `kBackoffMaxMs`, `backoffDelayMs()` | `BACKOFF_MIN_MS`, `BACKOFF_MAX_MS`, `backoff_delay_ms()` |
| No frame from the server | 90 s, then reconnect | `kIdleTimeoutMs` | `IDLE_TIMEOUT_MS` |
| Handshake; welcome after hello | 30 s each | `kConnectTimeoutMs` | `CONNECT_TIMEOUT_MS` |
| Commands waiting on the device | 16, more are answered `busy` | `kMaxQueuedCommands` | `MAX_QUEUED_COMMANDS` |
| `ttl_ms` | expired when ms since the device received the command ≥ `ttl_ms` (so 0 is always expired); missing means no deadline | | |
| `close` reasons | `revoked`: stop until the key changes; `rotated`, `replaced`: wait at least 30 s (backoff from n = 5); others: normal backoff | | |
| Largest incoming frame kept | ESP32 adapter: 15 KB (its WebSocket library; larger frames drop the connection) | | 16 KB by default (`RECEIVE_CAP_BYTES`, `Edge(max_frame=…)`); larger messages are skipped and the connection stays up |

Status names (`on_status`) are the same strings as the Arduino library's `edgeStatusName()`: `connecting`,
`connected`, `ready`, `disconnected`, `unauthorized`, `unavailable`, `revoked`, `invalid_capabilities`,
`server_error`. Error codes in `ack.error` are the same too: `expired`, `unknown_resource`, `unknown_command`,
`invalid_args`, `busy`, `result_too_large`, `failed`, or the handler's own message (here: the text of the exception it
raised).

## Layout

| File | What it does | Runs on |
|---|---|---|
| `agentruntime_edge/core.py` | The protocol core: declarations, capability document and its checks, frame handling, commands with dedup and `ttl_ms`, events, state, desired state, recheck, timers, backoff. No network I/O: it is given a `send(text)` function and fed frames. | MicroPython and CPython |
| `agentruntime_edge/ws.py` | A minimal RFC 6455 client on asyncio streams: the opening handshake with the `Authorization` header, masked text frames, ping/pong and close, fragment reassembly, a receive cap | MicroPython and CPython |
| `agentruntime_edge/tls.py` | The two pinned roots, the SSL context (`CERT_REQUIRED`), the clock check and `ntptime` | MicroPython and CPython |
| `agentruntime_edge/edge.py` | `Edge`: one asyncio task per connection attempt, with a reader, a writer and a 50 ms service loop for commands, desired state, state and timers | MicroPython and CPython |

## Differences from the Arduino core

- **Schemas.** Schemas are checked to be JSON objects of at most 16 KB, nothing more (spec D25). The Arduino core
  also refuses remote `$ref`s and an absolute `$id`; here the server's `invalid_capabilities` error reports those.
- **Commands** run in the service loop, not in the reader, so a handler may emit events and report state. Handlers
  may be `async`. A handler returns a dict (or `None` for `{}`; anything else becomes `{"value": …}`) and fails by
  raising.
- **Desired state.** `on_desired(desired)` returns `None` (applied: the last state with the desired keys is
  reported), a dict (reported as the state) or `False` (not applied, nothing reported).
- **Revoked.** `run()` returns. Call `set_key()` with a new key and `run()` again.
- **Oversize incoming messages** are skipped (read and dropped) without closing the connection.

## MicroPython specifics found while building

- `SSLContext.load_verify_locations(cadata=…)` takes one DER certificate per call. The unix port refuses PEM
  (`invalid cert`; tested on 1.24.1), and the Pico W build uses the same mbedTLS configuration without a PEM parser,
  so the roots are stored as base64 and loaded one by one; `Edge(cadata=…)` accepts PEM and converts it.
- `ssl.SSLContext(PROTOCOL_TLS_CLIENT)` defaults to `CERT_NONE` in MicroPython; the library sets `CERT_REQUIRED`.
- The ESP32 and Pico W builds of MicroPython 1.24 check certificate dates (`MBEDTLS_HAVE_TIME_DATE`), and a board's
  clock starts in 2000 (ESP32) or 2021 (Pico W). The library sets the clock with `ntptime` before connecting when the
  year is before 2025.
- `asyncio.open_connection()` imports `socket` on every call, and MicroPython looks for a `socket` module on
  `sys.path` before using the built-in one. On a slow filesystem this adds a delay to each connection attempt; on the
  unix port run from a network share it was up to 3 seconds.

## Testing a change

```sh
scripts/run-tests.sh                                   # unit tests, CPython and the unix port
scripts/run-conformance.sh                             # the ten checks on the unix port (ws://)
TLS=1 scripts/run-conformance.sh                       # the same over wss:// with a throwaway localhost certificate
micropython tests/tls_check.py --other-ca other.pem    # TLS against router.agentruntime.io (needs internet)
```

Run from a local filesystem: see the `socket` import note above.
