# AgentRuntime Edge for MicroPython

Connect a MicroPython board to [AgentRuntime](https://agentruntime.io). Workflows and agents send it commands, its
events start workflows, and its last reported state is kept. The board keeps one outbound TLS WebSocket to the
platform: no tunnel, no broker, no inbound port.

**Status:** 0.3.0 makes the **compact binary codec** the default: frames are five to ten times smaller than JSON,
the board sends the heartbeat (the platform no longer pings), and a board can announce a published device profile
instead of its capability document. JSON stays available with `Edge(codec="json")`. See
[Codecs](#codecs-compact-and-json), [Profiles](#profiles) and [Heartbeat](#heartbeat). **Update every board** when
the platform release that ships with 0.3.0 is live: a board on 0.2.0 then drops and re-opens its connection about
every 90 seconds while idle (see [Upgrading from 0.2.0](#upgrading-from-020)). **On a board short of RAM (an ESP32
without PSRAM, a Pico W), freeze the package into the firmware** ([Frozen firmware](#frozen-firmware)): frozen, the
compact codec costs no more heap than JSON, from `.mpy` files it costs about 21 KB more ([Memory](#memory)).

**Not yet run on hardware or against `router.agentruntime.io`**. It is written for MicroPython 1.24 or newer on ESP32
and on Raspberry Pi Pico W / Pico 2 W. Checked on the MicroPython unix port from the precompiled `.mpy` files of
the release zip: the unit tests on 1.24.1 and 1.29.0, and on 1.24.1, in both codecs, the ten conformance checks over
`ws://` and `wss://`, the codec checks C1-C11 and the reliability checks RC1-RC10 over `ws://`. See [What has not been checked](#what-has-not-been-checked).

It is a port of the [Arduino library](https://github.com/agentruntime-io/edge-arduino) with the same protocol,
constants and behaviour. Documentation: [Devices overview](https://docs.agentruntime.io/devices/overview),
[MicroPython library](https://docs.agentruntime.io/devices/micropython),
[Compatibility and porting](https://docs.agentruntime.io/devices/compatibility-and-porting).

## Install

On a board with network access (after connecting Wi-Fi in the REPL):

```python
import mip
mip.install("github:agentruntime-io/edge-micropython")             # the latest
mip.install("github:agentruntime-io/edge-micropython", version="v0.3.0")
```

From your computer, with the board on USB:

```sh
mpremote mip install github:agentruntime-io/edge-micropython@v0.3.0
```

This puts the package `agentruntime_edge` in `/lib`. It needs nothing else: `asyncio`, `ssl`, `ntptime` and
`hashlib` are built into the ESP32 and Pico W firmware. Modules that a board does not need are loaded only when
used: the journal, the file store and the persistent outbox (only with a store), the JSON codec (only with
`codec="json"`), and typed values and the profile checks (only with a profile). The package holds only the
board's half of the compact codec; the relay's half, used by the tests, is `tests/relaycodec.py`.

On a board short of RAM, compiling the source at import may run out of memory. Freeze the package into the firmware
([Frozen firmware](#frozen-firmware)), or use the precompiled package:
download `agentruntime_edge-0.3.0-mpy6.zip` from the
[v0.3.0 release](https://github.com/agentruntime-io/edge-micropython/releases/tag/v0.3.0) (`.mpy`
bytecode files, .mpy version 6, made with mpy-cross 1.24.1; tested on MicroPython 1.24.1 and 1.29.0) and copy its
`agentruntime_edge` folder to `/lib` on the board, for example with `mpremote cp -r agentruntime_edge :/lib/`.

## Upgrading from 0.2.0

- Install 0.3.0 on every board once the platform release that ships with it is live. That release moves the
  heartbeat to the board: the platform stops sending pings, so a 0.2.0 board, which waits 90 seconds for one, drops
  the connection and reconnects about every 90 seconds while idle. Its commands and events still work in between.
- `Edge(key)` now uses the compact codec. Your handlers, events and state do not change: they still get and give
  dicts keyed by name. Pass `codec="json"` to keep JSON.
- `Edge(heartbeat_s=…)` asks for a heartbeat interval; see [Heartbeat](#heartbeat).
- A command missing a field its schema marks required is refused `invalid_args` and its handler does not run.
- A result too large for a frame is answered with `result_truncated` instead of the result.
- After the platform refuses the board's profile (`unknown_profile`, `profile_mismatch`, `profile_not_allowed`), the
  board waits 150 to 300 seconds before trying again.
- From `.py` or `.mpy` files the compact codec takes about 21 KB more heap than JSON did. Freeze the package on
  boards short of RAM ([Frozen firmware](#frozen-firmware)), or use `codec="json"`.

## Upgrading from 0.1.0

- Install 0.2.0 on every board (see [Install](#install)); the platform no longer accepts 0.1.0.
- `emit()` returns an outcome string instead of `True`/`False`. Test it with `ok(outcome)`; the string says why an
  event was not kept.
- Events wait in an outbox until the platform acknowledges them, also while the board is offline.
- The library now writes to `/edge` on the board's file system (the journal, persistent events and a boot counter).
  Pass `store=False` to keep nothing; see [Storage](#storage).
- It uses more RAM: about 52 KB of heap when imported from `.mpy` files, plus up to about 25 KB for a full journal
  and outbox at the default sizes. On an ESP32 without PSRAM use the precompiled package and smaller limits.

## Quick start

1. In the AgentRuntime Console, open **Devices** and choose **Add endpoint**. Copy the secret it shows once
   (`are_…`).
2. Copy [`examples/relay_button.py`](examples/relay_button.py) to the board as `main.py`, set `WIFI_SSID`,
   `WIFI_PASS` and `EDGE_KEY`, and reset the board. It uses a relay on GPIO 26 and a button on GPIO 4 (ESP32), or
   GP15 and GP14 (Pico W).

```python
import asyncio
from machine import Pin
from agentruntime_edge import Edge

pin = Pin(26, Pin.OUT)
edge = Edge("are_…")                                # router.agentruntime.io:443, TLS
relay = edge.device("relay1", "Living room switch")

@relay.command("set_relay", {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"]}, "undoable")
def set_relay(args):
    pin.value(1 if args["on"] else 0)               # set, never toggle
    return {"relay": args["on"]}                    # raise an exception to fail

relay.event("button_pressed")
relay.state({"type": "object", "properties": {"relay": {"type": "boolean"}}})

asyncio.run(edge.run())                             # connect, reconnect, heartbeat, commands, state
# elsewhere, in your own tasks: await relay.emit("button_pressed", {"count": 1}); relay.report({"relay": True})
```

Connect Wi-Fi before `edge.run()`: the network is the application's job. A workflow step then calls the `devices`
tools: `device_command` with `set_relay {"on": true}` switches the relay and returns the device's answer; a device
trigger on `button_pressed` starts a workflow.

## Codecs: compact and JSON

`Edge(key)` uses the **compact codec**: binary WebSocket messages with a 3-byte header, fixed-width fields and CBOR
values. `Edge(key, codec="json")` sends protocol v2 JSON text instead, which is easier to read when you debug. The
first frame (the hello) tells the router which codec the session uses. Handlers, events and state look the same in
both: dicts keyed by name.

| Frame (relay with a button, one resource) | JSON | Compact |
|---|---|---|
| command `set_relay {"on": true}` | 154 B | 29 B (dynamic) or 25 B (profile) |
| ack `{"relay": true}` | 92 B | 18 B (dynamic) or 12 B (profile) |
| event `button_pressed {"count": 3}` | 128 B | 18 B (dynamic) or 13 B (profile) |
| ping / pong | 34 B | 3 B |

In compact sessions the board names a command by its **command key**: the first 8 bytes of SHA-256 of the command
id, as 16 hex characters. That key is what dedupe, the journal and rechecks use on the board, so a re-sent command is
still recognised. The command's `id` given to `on_interrupted` is that key.

The board states the largest frame body it accepts in the hello (`max_rx`, 4096 B by default with compact; the
receive cap `max_frame` with JSON). The router splits welcomes and recheck batches to fit.

## Profiles

Without a profile the hello carries the capability document built from your declarations (dynamic description).
In compact sessions the numbers of resources, commands and events come from the order you declare them in.

A **profile** is a published, numbered version of that document, kept in the platform's profile registry. A board
built against one announces only its number, version and hash: for the relay example the compact hello drops from
367 B to 104 B, and values can use the profile's fixed field types. Pass the profile and its wire table:

```python
PROFILE = (1042, 3, "924d33601fda955e")             # number, version, 8-byte wire hash (bytes or 16 hex characters)
TABLE = {"mode": "profile", "resources": [{"index": 0, "key": "relay1",
    "commands": [{"id": 1, "name": "set_relay", "args": [{"n": 1, "name": "on", "type": "bool", "required": True}],
                  "result": [{"n": 1, "name": "relay", "type": "bool"}], "args_encoding": "fixed",
                  "result_encoding": "fixed"}],
    "events": [{"id": 1, "name": "button_pressed", "fields": [{"n": 1, "name": "count", "type": "uint16"}],
                "encoding": "fixed"}],
    "state": [{"n": 1, "name": "relay", "type": "bool"}], "state_encoding": "fixed"}]}

edge = Edge("are_…", profile=PROFILE, table=TABLE)
relay = edge.device("relay1")
relay.command("set_relay", handler=set_relay)       # schemas are optional with a profile
relay.event("button_pressed")                       # declare durability and overflow here as usual
```

The table has the shape of the profile's wire table (see `tests/vectors/compact_frames.json`, `tables.profile`).
It gives the handlers their names: they still get and return dicts keyed by name. Before connecting, `validate()`
checks that every declared resource, command and event is in the table. A payload or state that does not fit the
profile's types is refused when you emit or report it (`not_accepted` / `False`, `last_error` `invalid_payload` or
`invalid_state`); a handler result that does not fit is answered `failed` with the error `invalid_result`. A profile
also works with `codec="json"` (the hello then carries `profile` instead of `capabilities`).

## Heartbeat

The board, not the router, keeps the connection alive. When it has received nothing for `H` seconds it sends a
ping, and when nothing arrives for `H` + 30 seconds it reconnects. Any frame counts, so a busy connection sends no
pings. The board asks for `H` in the hello (`Edge(heartbeat_s=…)`, 0 by default: the router's default of 120 s);
the router applies 30-240 s and says which in the welcome (`edge.heartbeat_s`). A ping the router sends is still
answered.

## What the library does for you

- Builds the capability document from `device()`, `command()`, `event()` and `state()`, checks it against the
  platform's rules before connecting (names, counts, classes, sizes; schemas only need to be JSON objects, the server
  validates them fully), and sends it in `hello`.
- Runs commands in its own task and answers each with `ack`. Before running one it checks, in order: that it belongs
  to the current session (the `epoch` from `welcome`; else `stale_session`), its admission deadline (`ttl_ms`; else
  `expired`), whether it already ran (a repeated id gets the first answer with `replayed: true` and the handler does
  not run again), replay protection and latest-wins for the command kinds that need them (`stale_command`,
  `superseded`), and, for journal-tracked commands, a free journal slot and flash write budget (`journal_full`,
  `journal_busy`, `storage_failed`). Every refusal means the command did not run. Handlers may be plain or `async`
  functions. A handler still running when the connection changes finishes, and its answer is sent after the next
  `welcome`.
- Keeps a **command journal** in flash for the commands the platform marks journal-tracked (the `confirmed`
  delivery, or `tracking="journal"`): the intent is written before the handler runs and the outcome after, so after a
  power cut the board can still say whether a command ran, never ran, or was interrupted while running. Interrupted
  commands are never run again; `@edge.on_interrupted` may read the hardware and settle them.
- Keeps every event in an **outbox** until the platform acknowledges it, and replays what was kept after a reconnect
  or (for `durability="persistent"` events) a restart, oldest first, within the platform's rate limits. `emit()`
  returns an outcome: `"persisted"` or `"buffered_volatile"` when kept (`ok(outcome)` is true), else
  `"rejected_capacity"`, `"rejected_budget"`, `"rejected_size"`, `"storage_failed"`, `"rejected_rate"` or
  `"not_accepted"`. Records dropped by the overflow rule or `max_age_s` are reported to the platform as drop reports.
- Sends plain state at most once a second per device (the latest wins) and again after every reconnect. With
  `state(schema, history="ram")` (or `"persistent"`) every change is a record in the outbox instead, so changes made
  while offline all arrive.
- Applies a desired state set in the cloud through your `on_desired` handler, then reports the state, and answers
  the platform's rechecks of commands whose outcome it did not learn.
- Reports its storage health (journal slots, outbox use, write budget, drops, failures) in `hello` and in `health`
  frames when something degrades.
- Reconnects after any drop with exponential backoff and jitter, 1 to 60 seconds. After `rotated` or `replaced` it
  waits at least 30 seconds. When the platform restarts a router it says how long to wait (`reconnect_after_ms`), or
  answers 503 with `Retry-After`; the library waits that long instead. After `revoked`, `run()` returns; call
  `set_key()` with a new secret and `run()` again.
- Verifies the server certificate against two pinned roots (`agentruntime_edge/tls.py`). MicroPython's ESP32 and
  Pico W builds check certificate dates, so when the clock looks unset (before 2025) the library sets it with
  `ntptime` before connecting, and carries on (and retries with backoff) if NTP fails.
- Skips incoming messages over 16 KB (`Edge(max_frame=…)` to change) without dropping the connection.
- Sends a ping after `H` seconds without a frame from the router and reconnects after `H` + 30 s
  ([Heartbeat](#heartbeat)).

Make physical commands idempotent (set on or off, never toggle) where you can. For one-shot actions that must not
run twice (dispense, unlock), declare them `final` or `delivery="confirmed"`: the platform then tracks them through
the journal, and reports "uncertain" instead of guessing when it cannot know.

### Storage

The journal, the persistent events and a boot counter live in a directory: `/edge` on the board's file system by
default (littlefs on ESP32 and Pico W). On the unix port and CPython nothing is kept unless you pass
`store="some/dir"`. `store=False` keeps nothing on a board: it then announces no journal, the platform refuses
journal-tracked commands unless an admin accepts a weaker guarantee, and persistent events need `fallback="ram"`.
Defaults: 16 journal slots, 32 RAM records (8 KB), 64 persistent records of up to 256 bytes, and at most 1200 flash
writes an hour (burst 60; a journal-tracked command or a persistent record costs 2). `edge.wipe_store()` is a factory
reset.

## API

| Call | |
|---|---|
| `Edge(key, host="router.agentruntime.io", port=443, path="/v1/edge/connect", tls=True, cadata=None, fw=None, max_frame=16384, store=None, journal_slots=16, outbox_ram=32, outbox_ram_bytes=8192, outbox_persistent=64, codec="compact", profile=None, table=None, heartbeat_s=0, max_rx=None)` | `tls=False` only for the local conformance server; `cadata` (PEM) replaces the pinned roots; `store` see [Storage](#storage); `codec` `"compact"` or `"json"`; `profile` and `table` see [Profiles](#profiles); `heartbeat_s` see [Heartbeat](#heartbeat); `max_rx` the largest frame body accepted (4096 with compact) |
| `edge.device(key, name=None)` → `Resource` | Declare a device (keys match `^[a-z][a-z0-9_]{0,62}$`) |
| `@r.command(name, input_schema=None, cls="final", description=None, delivery=None, max_queue_s=None, tracking=None, retry=None, max_trigger_age_s=None)` | Decorator; or `r.command(name, schema, cls, handler=fn)`. `cls`: `read_only`, `undoable` or `final`. The handler gets the arguments (a dict) and returns a dict (or `None`); raise to fail with the exception text as the error. `delivery`: `online_only`, `queue_until_expiry`, `desired_state` or `confirmed` (default by class); `tracking="journal"` and `retry="never"` make it stricter |
| `r.event(name, payload_schema={"type": "object"}, description=None, durability=None, fallback=None, overflow=None, max_age_s=None)` | `durability`: `ram` (default) or `persistent`; `fallback="ram"` (persistent events only); `overflow`: `drop_oldest` (default) or `drop_newest`; `max_age_s` 1-604800 |
| `r.state(state_schema, history=None)` | Schemas are dicts or JSON strings. `history`: `off` (default), `ram` or `persistent` |
| `await r.emit(event, payload=None, key=None)`, `r.emit_nowait(…)` | Keep an event and send it; returns the outcome string (`ok(outcome)`). `key` is an optional business idempotency key |
| `r.report(state)` | Report the current state (a dict); `False` when not kept |
| `@r.on_desired` | `fn(desired)` gets only the keys to set. Return `None` when applied (the last state with those keys set is reported), a dict to report as the state, or `False` when not applied. Runs after every welcome and change: make it idempotent |
| `@edge.on_interrupted` | `fn(info)` once per interrupted journal-tracked command after each start (`info`: `id`, `seq`, `resource`, `command`). Return a dict or `True` (it ran: done), `False` or raise (it did not: failed), `None` (cannot tell: it stays uncertain) |
| `await edge.run()`, `edge.start()` (a task), `edge.stop()` | Run the connection |
| `edge.ready`, `edge.stopped`, `edge.accepted(device, command=None)`, `edge.pending(…)`, `edge.unavailable(device, command)` | Connection and approval state; `unavailable` gives the platform's reason (for example `journal_required`) |
| `edge.storage_health()`, `edge.generation`, `edge.boot`, `edge.epoch`, `edge.wipe_store()` | Storage health block, identity, factory reset |
| `edge.codec`, `edge.heartbeat_s` | `"compact"` or `"json"`; the heartbeat in use (the welcome's) |
| `edge.on_status = fn(status, detail)`, `edge.log = fn(line)`, `edge.last_error`, `edge.endpoint_id` | Diagnostics. Status values are the constants `CONNECTING`, `CONNECTED`, `READY`, `DISCONNECTED`, `UNAUTHORIZED`, `UNAVAILABLE`, `REVOKED`, `INVALID_CAPABILITIES`, `SERVER_ERROR` |
| `edge.set_key(key)`, `edge.capability_document()`, `edge.validate()` | |

New or changed commands after the first connection wait for an admin's approval in the Console; until then
`edge.pending("relay1", "set_relay")` is true and the platform does not send that command.

## Frozen firmware

Freezing the package builds its bytecode into the firmware: it runs from flash and does not use heap for code. This
is the way to fit the library on an ESP32 without PSRAM. You need the MicroPython source and the port's toolchain
(ESP-IDF for ESP32, the Pico SDK toolchain for RP2); see the port's README in the MicroPython repository.

1. Put this repository's `agentruntime_edge` folder next to a `manifest.py`:

   ```python
   # manifest.py for ESP32 (board ESP32_GENERIC)
   include("$(MPY_DIR)/ports/esp32/boards/manifest.py")
   package("agentruntime_edge")
   ```

   For a Raspberry Pi Pico W (board RPI_PICO_W) include that port's manifest instead:

   ```python
   include("$(MPY_DIR)/ports/rp2/boards/manifest.py")
   package("agentruntime_edge")
   ```

   `package()` looks for the folder next to the manifest; add `base_path="…"` if it is elsewhere.

2. Build and flash with the manifest:

   ```sh
   make -C mpy-cross
   # ESP32 (with ESP-IDF set up); then flash with: make BOARD=ESP32_GENERIC deploy
   cd ports/esp32 && make BOARD=ESP32_GENERIC submodules && make BOARD=ESP32_GENERIC FROZEN_MANIFEST=/path/to/manifest.py
   # Pico W; then copy build-RPI_PICO_W/firmware.uf2 to the board in BOOTSEL mode
   cd ports/rp2 && make BOARD=RPI_PICO_W submodules && make BOARD=RPI_PICO_W FROZEN_MANIFEST=/path/to/manifest.py
   ```

   The unix port takes the same `FROZEN_MANIFEST` (include `$(PORT_DIR)/variants/standard/manifest.py` instead),
   which is how the frozen figures in [Memory](#memory) were measured.

3. Do not also copy the package to `/lib`: a copy on the file system is found first and loaded into RAM.

**Prebuilt firmware.** The [v0.3.0 release](https://github.com/agentruntime-io/edge-micropython/releases/tag/v0.3.0)
has MicroPython v1.24.1 with this package frozen in, built with the manifests above:

| Board | File | Flash it |
|---|---|---|
| ESP32 (ESP32_GENERIC) | `agentruntime_edge-0.3.0-micropython-1.24.1-ESP32_GENERIC.bin` | `esptool.py --chip esp32 erase_flash`, then `esptool.py --chip esp32 write_flash -z 0x1000 <file>` |
| Raspberry Pi Pico W (RPI_PICO_W) | `agentruntime_edge-0.3.0-micropython-1.24.1-RPI_PICO_W.uf2` | copy it to the board in BOOTSEL mode |

Built with ESP-IDF v5.2.2 and with the Pico SDK 2.0.0 (Arm GNU Toolchain 13.3.Rel1). The ESP32 app leaves 331,280 bytes
of its 2,031,616-byte partition free, the Pico W image about 327,000 bytes of its 1,228,800. **Neither image has been booted
on a board yet.** Pico 2 W and other boards: build your own with the recipe above.

## Memory

Measured on the 64-bit MicroPython 1.24.1 unix port with `tests/heap_check.py`: `gc.mem_alloc()` after
`import asyncio, gc`, then after `from agentruntime_edge import Edge`, then after the demo device (one resource,
one command, one event, state, `store=False`) is connected to `tests/compact_relay.py` (the same local relay for both
codecs). 64-bit builds use more heap than an ESP32 or a Pico W, so compare the rows with each other rather than with
a board's free heap.

| Package loaded from: import / connected | 0.2.0, JSON | 0.3.0, JSON | 0.3.0, compact |
|---|---|---|---|
| `.py` source | 77.5 / 89.8 KB | 75.5 / 89.8 KB | 75.5 / 103.8 KB |
| `.mpy` files (mpy-cross 1.24.1) | 70.4 / 82.6 KB | 68.1 / 82.1 KB | 68.1 / 103.7 KB |
| `.mpy` files, `mpy-cross -O3` | 68.4 / 80.5 KB | 66.2 / 80.2 KB | 66.2 / 101.3 KB |
| frozen into the firmware | 18.2 / 30.4 KB | 16.9 / 30.3 KB | 16.9 / 30.2 KB |

**Frozen, compact costs no more heap than JSON.** The compact codec keeps no per-session state and is a handful of
functions, so frozen it costs about what the JSON codec does. **From `.py` or `.mpy` files it costs about 21 KB
more**: MicroPython copies a module's bytecode into the heap when it loads it from the file system, and the JSON
codec's work is done by the built-in `json` module, which takes no heap. On a board short of RAM, freeze the package
([Frozen firmware](#frozen-firmware)); MicroPython 1.25 and later can also run `.mpy` files from flash through ROMFS
on ports that support it (not tried here). The frames themselves are five to ten times smaller than JSON.

## Conformance server

The conformance server lives in the Arduino library's repository
([`conformance/`](https://github.com/agentruntime-io/edge-arduino/tree/main/conformance), Go). It plays the platform on
your desk: the checks of the compatibility checklist, with `-compact` the codec checks C1-C11, and with
`-reliability` the reliability checks RC1-RC10 (journal, outbox, epoch, deadlines, drain). A server with the compact
codec runs each group once per codec and starts the client itself for every pass, adding the pass's flags
(`--codec`, `--compact-checks`, `--profile N`, `--profile-hash`, `--max-rx`, `--reliability --store DIR`);
`tests/conformance_client.py` takes all of them. To run it against this library on the MicroPython unix port, with
both repositories side by side:

```sh
git clone https://github.com/agentruntime-io/edge-arduino ../edge-arduino
scripts/run-conformance.sh                       # the checklist, JSON then compact (needs Go and micropython on PATH)
COMPACT=1 scripts/run-conformance.sh             # the codec checks C1-C11, both codecs, about 10 minutes
RELIABILITY=1 scripts/run-conformance.sh         # the reliability checks RC1-RC10, both codecs, about 10 minutes
CODEC=json scripts/run-conformance.sh            # one codec only; MICROPYTHON=python3 to run on CPython; TLS=1 for wss://
```

With an older server (no `-client` flag) the script starts the client itself, in JSON.

To test a board against it: `go run . -quick -addr 0.0.0.0:8787` in `conformance/`, then set `TEST_SERVER` in the
example to your computer's address (the example then uses `codec="json"`). The key `are_ep_conformance_localtest` is
a fixed test value for the local server only; it is not an AgentRuntime key and works nowhere else. Type `b` and
Enter in the REPL console for the burst.

`tests/compact_relay.py` is a minimal local relay for either codec (no key check, no schema checks), for trying a
session over a real socket: `python3 tests/compact_relay.py --command`, then
`micropython tests/conformance_client.py --port 8793 --codec compact`.

## Tests

```sh
scripts/run-tests.sh            # unit tests (codec and golden vectors, core in both codecs, journal, outbox,
                                # WebSocket framing) on CPython and the unix port
scripts/run-conformance.sh      # the library over real sockets against the conformance server
```

The golden vectors in `tests/vectors/compact_frames.json` come from agentruntime-mcp-go (`relay/edgecodec`): the
library's codec must encode each frame a board sends to exactly its bytes and decode each frame it receives, and
`tests/relaycodec.py` (the relay's side) must do both for every frame. `tests/conformance/profile_901.json` and
`profile_902.json` are the conformance server's test profiles.

To build the unix port: clone [micropython](https://github.com/micropython/micropython) at v1.24.1 or newer, then
`make -C mpy-cross && make -C ports/unix submodules && make -C ports/unix`.

## What has not been checked

- Nothing has run on an ESP32 or a Pico W yet: memory use (TLS plus the heap on an ESP32 without PSRAM), TLS inside
  asyncio on those ports, `ntptime` at boot, littlefs behaviour on a power cut during a write, and the example's pins
  and button are untested. See [Memory](#memory) for the unix-port figures; a full journal and outbox (16 + 32 + 64
  records, default sizes) take about 25 KB more.
- The compact codec has been checked against the golden vectors, the conformance server (checklist, C1-C11 and
  RC1-RC10 in both codecs) and a local relay, not against the live router. Heap figures for frozen firmware are from the
  unix port; the ESP32 and Pico W images on the release were built, not booted.
- The full one-hour conformance soak, the one-hour reliability outage (`-outage 1h`; the quick run uses 2 minutes),
  and the live validation case against `router.agentruntime.io` with a real endpoint, have not been run.
- `sleep()` and `idle()` (sleepy devices) are not in this library.
- MQTT transport (planned as a second transport class) is not built yet.

## Porting

[PORTING.md](PORTING.md) has the constants table shared with the Arduino library and how this port is laid out. The
protocol itself is described in the Arduino library's
[PORTING.md](https://github.com/agentruntime-io/edge-arduino/blob/main/PORTING.md).

## License

MIT, see [LICENSE](LICENSE).
