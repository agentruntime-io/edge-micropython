# Porting notes: the MicroPython client

This library is a port of the protocol core of the [Arduino library](https://github.com/agentruntime-io/edge-arduino)
(`src/edge/EdgeClient.cpp`) to MicroPython. The protocol itself (frames, rules, the capability document and the
conformance checklist) is described in that repository's
[PORTING.md](https://github.com/agentruntime-io/edge-arduino/blob/main/PORTING.md); this file covers what is
specific to this port and the constants both libraries must share. The compact codec is a port of
agentruntime-mcp-go `relay/edgecodec` (the relay's codec), checked against its golden vectors.

## Shared constants

Both libraries use these values. A change to one is a change to both, and to the conformance server.

| Constant | Value | Arduino (`EdgeProtocol::`) | MicroPython (`agentruntime_edge.core`) |
|---|---|---|---|
| Protocol version | 2 (every JSON frame carries `"v":2`; v1 is refused) | `kProtocolVersion` | `PROTOCOL_VERSION` |
| Codec | compact by default (binary messages, `codec_version` 1); JSON with `codec="json"`. The hello's first byte picks it: `0x01` compact, `{` JSON | | `Edge(codec=…)`, `codec_compact.CODEC_VERSION` |
| Largest compact frame body | 65,534 B (0xFFFF marks the extended length, which only MCP frames may use) | | `codec_compact.MAX_BODY` |
| `hello.max_rx` | the largest frame body the board accepts: 4096 B with compact, the receive cap with JSON | | `MAX_RX_BYTES`, `Edge(max_rx=…)` |
| Largest frame, both directions | 64 KB | `kMaxFrameBytes` | `MAX_FRAME_BYTES` |
| Capability document | 128 KB (and the `hello` frame 64 KB) | `kMaxDocumentBytes` | `MAX_DOCUMENT_BYTES` |
| Each JSON Schema | 16 KB | `kMaxSchemaBytes` | `MAX_SCHEMA_BYTES` |
| Resources per endpoint; commands and events per resource | 32; 32; 32 | `kMaxResources`, `kMaxCommands`, `kMaxEvents` | `MAX_RESOURCES`, `MAX_COMMANDS`, `MAX_EVENTS` |
| JSON nesting | 32 levels | `kJsonNestingLimit` | `JSON_NESTING_LIMIT` |
| Volatile command ids remembered per resource (dedupe and recheck) | 32 | `kDedupWindow` | `DEDUP_WINDOW` |
| Live outbox records (default; `welcome.limits` may change it) | 10 per second, burst 50 | `kEventRatePerSecond`, `kEventBurst` | `EVENT_RATE_PER_SECOND`, `EVENT_BURST` |
| Replayed records (made before the connection's `welcome`) | 20 per second, burst 50 | | `REPLAY_PER_SECOND`, `REPLAY_BURST` |
| Unacked records in flight | 8 | | `EVENT_WINDOW` |
| An unacked record with no answer is sent again | after 30 s | | `RESEND_MS` |
| Command journal (MicroPython: files) | 16 slots (4-64), records of at most 256 bytes, results over 192 bytes stored as null (`rt`) | | `JOURNAL_SLOTS` |
| RAM outbox | 32 records, 8 KB; a record of at most 1 KB while offline | | `OUTBOX_RAM_RECORDS`, `OUTBOX_RAM_BYTES` |
| Persistent outbox (MicroPython: files) | 64 records of at most 256 bytes | | `OUTBOX_PERSISTENT_RECORDS` |
| Flash write budget (file store) | 1200 per hour, burst 60; a journal-tracked command reserves 2, a persistent record costs 2 | | `WRITE_BUDGET_PER_HOUR`, `WRITE_BUDGET_BURST` |
| Health frames | when the `degraded` list changes (at most every 10 s), other changes at most every 5 minutes | | `HEALTH_CHANGE_MS`, `HEALTH_INTERVAL_MS` |
| Drop reports covering persistent records | written to flash at most once a minute | | `outbox.DROP_WRITE_MS` |
| State | at most 1 per second per resource, latest wins, re-sent after each welcome | `kStateIntervalMs` | `STATE_INTERVAL_MS` |
| Backoff | after n failures (n = 0 after a welcome) wait uniform [cap/2, cap], cap = min(60 s, 2^(n+1) s), never under 1 s | `kBackoffMinMs`, `kBackoffMaxMs`, `backoffDelayMs()` | `BACKOFF_MIN_MS`, `BACKOFF_MAX_MS`, `backoff_delay_ms()` |
| Heartbeat `H` | asked in `hello.heartbeat_s` (0: the router's default), applied by the router (default 120 s, range 30-240) and given in `welcome.heartbeat_s` | | `HEARTBEAT_DEFAULT_S`, `Edge(heartbeat_s=…)` |
| Nothing received | after `H`: the board sends one ping; after `H` + 30 s: reconnect. Any frame counts. The router no longer pings (a ping it sends is still answered) | | `HEARTBEAT_GRACE_MS` |
| Handshake; welcome after hello | 30 s each | `kConnectTimeoutMs` | `CONNECT_TIMEOUT_MS` |
| Commands waiting on the device | 16, more are answered `busy` | `kMaxQueuedCommands` | `MAX_QUEUED_COMMANDS` |
| `ttl_ms` | expired when ms since the device received the command ≥ `ttl_ms` (so 0 is always expired); missing means no deadline | | |
| `close` reasons | `revoked`: stop until the key changes; `rotated`, `replaced`: wait at least 30 s (backoff from n = 5); `server_shutdown` with `reconnect_after_ms`: wait exactly that, no backoff step; others: normal backoff | | |
| HTTP 503 with `Retry-After` | wait min(Retry-After, 60 s), no backoff step | | `RETRY_AFTER_MAX_MS` |
| Largest incoming frame kept | ESP32 adapter: 15 KB (its WebSocket library; larger frames drop the connection) | | 16 KB by default (`RECEIVE_CAP_BYTES`, `Edge(max_frame=…)`); larger messages are skipped and the connection stays up |

Status names (`on_status`) are the same strings as the Arduino library's `edgeStatusName()`: `connecting`,
`connected`, `ready`, `disconnected`, `unauthorized`, `unavailable`, `revoked`, `invalid_capabilities`,
`server_error`. Error codes in `ack.error` are the same too: `unknown_resource`, `unknown_command`, `invalid_args`, `busy`,
`invalid_result` (a result that does not fit the profile), `failed`, or the handler's own message (here: the text of the exception it raised). Refusals
before execution are `error` frames naming the command id, each meaning "not executed": `stale_session`, `expired`,
`stale_command`, `superseded`, `journal_full`, `journal_busy`, `storage_failed`. `emit()` outcomes are the strings
`persisted`, `buffered_volatile`, `rejected_capacity`, `rejected_budget`, `rejected_size`, `storage_failed`,
`rejected_rate`, `not_accepted` (the Arduino `EdgeEmit` names in lower case).

## Layout

| File | What it does | Runs on |
|---|---|---|
| `agentruntime_edge/core.py` | The protocol core: declarations (with delivery and durability), capability document and its checks, hello/welcome (epoch, generation, limits, heartbeat), the command receive path (epoch, deadline, dedupe, replay protection, latest-wins, journal reservation, stages), recheck answers, outbox sending (window, buckets, acks, resends), state (plain and history), desired state, storage health, the heartbeat and timers, backoff and the reconnect hint, and `MemoryStore`. It works on v2 frames (dicts, or JSON text it builds) and hands them to a codec object; it is given a `send(data)` function and fed messages. No network I/O. | MicroPython and CPython |
| `agentruntime_edge/journal.py` | The command journal: slots, intent and outcome writes, eviction order, evicted max and high-water mark per generation, retirement | MicroPython and CPython |
| `agentruntime_edge/outbox.py` | The event outbox: RAM and persistent records, capacity and overflow rules, `emit()` outcomes, drop reports, expiry, acks | MicroPython and CPython |
| `agentruntime_edge/store.py` | `FileStore` (one file per record in a directory, written as a temporary file plus a rename). Loaded only with a store path or a `FileStore` | MicroPython and CPython |
| `agentruntime_edge/ws.py` | A minimal RFC 6455 client on asyncio streams: the opening handshake with the `Authorization` header, masked text and binary frames, ping/pong and close, fragment reassembly, a receive cap | MicroPython and CPython |
| `agentruntime_edge/codec_compact.py` | The compact codec, the board's half only: frame header, CBOR subset, the code tables, and the frame layouts a board sends (hello, ack, stage, outcome, error, event, drop report, state, sleep, health, ping, pong) and receives (welcome, command, recheck, journal_ack, event_ack, desired, close, error, ping, pong). `Compact` is the codec object the core uses; it keeps no state | MicroPython and CPython |
| `agentruntime_edge/codec_typed.py` | Typed values of a profile (CBOR maps keyed by field number, the fixed positional encoding), the profile's numbering and the value checks. Loaded only with a profile | MicroPython and CPython |
| `tests/relaycodec.py` (not in the package) | The relay's side: a complete port of agentruntime-mcp-go `relay/edgecodec` (both directions, map frames, the session), for the tests and `tests/compact_relay.py` | MicroPython and CPython |
| `agentruntime_edge/codec_json.py` | The JSON codec (v2 text frames). Loaded only with `codec="json"` | MicroPython and CPython |
| `agentruntime_edge/profile.py` | The profile reference and the check of the declarations against the profile's table. Loaded only with a profile | MicroPython and CPython |
| `agentruntime_edge/outbox_store.py` | The persistent part of the outbox: loading records from earlier boots, writing persistent records and drop reports. Loaded only with a persistent store | MicroPython and CPython |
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

## The compact codec in this port

- **One core, two codecs.** The core builds v2 frames as before (dicts for small frames, JSON text for acks and outbox
  records) and passes them to the codec: `codec_json.JSON` sends text, `codec_compact.Compact` turns the v2 frame
  into a compact frame (JSON text is parsed first). Incoming frames are decoded into the same v2 dicts. Handlers,
  events and state never see the codec.
- **Command keys.** A compact command carries `ck` (the first 8 bytes of SHA-256 of the command id), not the id. The
  board uses its 16 hex characters as the command's id everywhere: the RAM answer window, the journal, dedupe and
  rechecks. Answers name the attempt by `seq`: in compact sessions the core adds `seq` (and, to acks, `resource` and
  `command`) from the command to every frame about it, including stored answers sent again and answers kept for
  the next connection, so the codec keeps no command memory. A board that switches codec between boots does not find
  journal entries written under the other codec (the ids differ).
- **Heap.** Every module global and every function costs heap even when frozen, so the device codec is a few large
  functions, keeps no state (the core passes itself: generation, boot and the numbering), and has its code tables as
  tuples (`ERRORS`, and `CODES` for the small ones). Dynamic numbering reads the core's declarations directly.
- **Dynamic numbering** (no profile): resources in declaration order from 0, commands and events from 1 in the order
  declared. MicroPython dicts do not keep insertion order, so `capability_document()` writes the commands and events
  objects as text in declaration order: the relay numbers them from the document's key order.
- **Records.** Event, drop report and history state ids carry generation and boot only when they differ from the
  session's (generation from the welcome, boot from the hello). A record without `age_ms` or `ts` (after a restart)
  is sent with "time unknown"; `age_ms: 0` sends no time field.
- **Typed checks.** With a profile, a payload or state is test-encoded when it is kept (refused `invalid_payload` /
  `invalid_state`), and a handler result after the handler runs (answered `failed`, `invalid_result`). Args that do
  not decode under the profile, and args without a field the input schema lists in `required` (both codecs), are
  refused `error invalid_args` (not executed) after the usual epoch, deadline and dedupe checks (conformance C6).
- **Results larger than any frame** (over 64 KB as JSON) are answered with `result_truncated: true` and no result;
  the status stays (conformance C11). The journal records the result as truncated.
- **Profile refusals** (`unknown_profile`, `profile_mismatch`, `profile_not_allowed` in answer to the hello): the
  board drops the connection, reports `invalid_capabilities` with the code, and tries again after 2.5-5 minutes
  (`REFUSAL_MIN_MS`, `REFUSAL_MAX_MS`; spec 2.6, conformance C4 and C5).
- **Frames the codec cannot read** are logged and skipped, as invalid JSON is. A text message on a compact session
  (or binary on a JSON one) is skipped too (conformance C1). A compact frame whose length does not match, or with the
  extended length on a frame other than MCP, gets `error invalid_frame` and the board closes the connection
  (spec 3.1, conformance C2). Map frames (OTA, rekey, MCP) are not decoded: this library has none of those features.
- **The hello** carries tail keys 1-6, 8 and 10 (fw, lib, journal, outbox, storage, hardware id, capabilities, other
  features); the library has nothing for 7, 9, 11 and 12 (OTA, MCP, other device fields).
- **Where the spec and the Go codec differ, this port follows the Go codec**: ack and outcome carry `u8 res, u8 cmd`
  after `seq`; the error text is a `str8`; error codes 48-50 (`hello_timeout`, `json_too_deep`,
  `invalid_state_history`) exist; the hello tail has keys 11 (`device.ota`) and 12 (other device fields) and hello
  flag bit 6 (clock set) is never set; a welcome tail carries only key 1 (`mcp_frame_bytes`, when not 65536); an empty
  object in a CBOR-encoded typed value is no bytes (no required-field check); undeclared result keys are allowed only
  when the result encoding is CBOR; a fixed-encoding `float32` reads back as its shortest decimal; `ttl_ms` is
  clamped to 65,535; an unknown close reason is sent as `protocol_error`.

## Reliability (protocol 2) in this port

- **Admission is serialized by the scheduler.** Commands run one at a time in the service loop. Everything from the
  epoch check to the journal's intent write is synchronous code (file writes included), so asyncio cannot run the
  reader (a `welcome`, a `close`) in the middle of an admission, and a session change can never interleave with one.
  The only await is the handler call: a handler that awaits across a session change finishes, its outcome is
  committed, and its `ack` goes on the current connection or, if the connection dropped, after the next `welcome`.
  A recheck that arrives while it runs is answered `executing`. As in the Arduino library, commands received before
  a drop still run while their epoch is the latest one (the queue is kept, and run while the client waits to
  reconnect); a command that arrives on a connection before that connection's `welcome` is refused `stale_session`.
  Answers that cannot go out (16 at most) are sent right after the next `welcome`, before the recheck answers. A
  full command queue answers `journal_busy` to journal-tracked commands and `ack failed busy` to the others.
- **Store.** One file per record in a directory (`/edge` on boards): `jh` (journal id and generation), `j0`... (journal
  records), `o0`... (persistent outbox records), `boot` (the boot counter). Each write is a temporary file plus a
  rename. A store that cannot be opened, or whose boot counter cannot be written, is not used that boot: the board
  announces no journal and no persistent outbox, uses a random boot number, and health says `storage_failed`.
- **Journal records** carry one field beyond the spec's list: `k`, `"resource/command"` (as in the Arduino library), so
  `on_interrupted` can say which command was interrupted and latest-wins survives a restart. It is left out when a
  record would be over 256 bytes. A verdict (`st: "v"`) is "done" when `e` is null, else "failed" with `e`.
- **Dedupe.** Journal-tracked commands are deduplicated only from the journal, never from the RAM window (volatile
  commands use the window). A journal-tracked command that finished in this boot but whose outcome write failed
  keeps its ack in RAM: a duplicate gets that ack with `replayed: true, recorded: false`, and a recheck the same
  result with `recorded: false`. After a restart its entry reads interrupted.
- **Store health.** After a failed write the store counts as failed for 60 s (`storage_failed` in health,
  journal-tracked commands refused `storage_failed`); a successful write clears it.
- **Outbox.** Overflow drops only unsent records of this boot; drop reports coalesce per (resource, event, reason,
  generation), at most 32 ranges, and stop collecting once sent. A persistent event that could not be written and
  has no fallback gives its `hseq` back, so it leaves no false gap. History states keep the 1-per-second spacing but
  are not counted against the live bucket. Records are sent with half a token kept back in each bucket: the platform
  counts by arrival time, and a record sent exactly at the limit can arrive early after jitter. Any `error` frame
  naming a record other than `rate_limited`, `slow_down`, `unavailable` and `not_ready` drops the record.
- **RAM use.** Journal entries are kept in RAM without their results (results are read back from the file when a
  duplicate or a recheck needs them). Outbox records keep their JSON text only.
- **Test hook.** `edge.test_fault = fn(point, frame)` is called for journal-tracked commands at boundaries 3-7 of the
  spec's fault matrix (frame taken for admission before any check, intent committed, right before the handler, right
  after it, outcome committed); returning True drops the connection there and the command goes on. The reliability
  test device (`tests/reliability_client.py`) uses it for `args.fault` and `EDGE_TEST_FAULT=<point>:<crash|drop>`.

## MicroPython specifics found while building

- MicroPython dicts do not keep insertion order (checked on the 1.24.1 unix port): anything whose order is on the
  wire, such as the capability document's commands and events, is written as text.
- A package `__init__.py` with a module-level `__getattr__` (used here to load `FileStore` on first use) is asked
  for every name in `from agentruntime_edge import tls` before MicroPython imports the submodule; it must import the
  submodule itself, or the import fails. CPython imports the submodule after an `AttributeError`.
- Code loaded from `.mpy` files lives on the heap; frozen code does not, but module globals and function objects
  do. On the 64-bit unix port the device codec takes about 16-22 KB of heap from `.mpy` and about 1 KB frozen (see the
  README's Memory section).
- `SSLContext.load_verify_locations(cadata=…)` takes one DER certificate per call. The unix port refuses PEM
  (`invalid cert`; tested on 1.24.1), and the Pico W build uses the same mbedTLS configuration without a PEM parser,
  so the roots are stored as base64 and loaded one by one; `Edge(cadata=…)` accepts PEM and converts it.
- `ssl.SSLContext(PROTOCOL_TLS_CLIENT)` defaults to `CERT_NONE` in MicroPython; the library sets `CERT_REQUIRED`.
- The ESP32 and Pico W builds of MicroPython 1.24 check certificate dates (`MBEDTLS_HAVE_TIME_DATE`), and a board's
  clock starts in 2000 (ESP32) or 2021 (Pico W). The library sets the clock with `ntptime` before connecting when the
  year is before 2025.
- `asyncio.open_connection()` imports `socket` on every call, and MicroPython looks for a `socket` module on
  `sys.path` before using the built-in one. On a slow filesystem this adds a delay to each connection attempt; on the
  unix port run from a network share it was up to 3 seconds. `ws.py` imports `socket` once at load, so later
  imports are a `sys.modules` lookup and reconnects do not touch the file system for it.

## Testing a change

```sh
scripts/run-tests.sh                                   # unit tests and golden vectors, CPython and the unix port
scripts/run-conformance.sh                             # the base checks on the unix port (ws://)
TLS=1 scripts/run-conformance.sh                       # the same over wss:// with a throwaway localhost certificate
RELIABILITY=1 scripts/run-conformance.sh               # the reliability checks RC1-RC10 (add TLS=1 for wss://)
micropython tests/tls_check.py --other-ca other.pem    # TLS against router.agentruntime.io (needs internet)
```

Run from a local filesystem: see the `socket` import note above.
