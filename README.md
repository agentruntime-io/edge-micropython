# AgentRuntime Edge for MicroPython

Connect a MicroPython board to [AgentRuntime](https://agentruntime.io). Workflows and agents send it commands, its
events start workflows, and its last reported state is kept. The board keeps one outbound TLS WebSocket to the
platform: no tunnel, no broker, no inbound port.

**Status:** 0.1.0, **not yet run on hardware**. It is written for MicroPython 1.24 or newer on ESP32 and on Raspberry
Pi Pico W / Pico 2 W. On the MicroPython unix port (1.24.1 and 1.29.0) and on CPython it passes its unit tests and
the ten checks of the Edge conformance server, over `ws://` and over `wss://`; on the unix port it also completed a
TLS handshake with `router.agentruntime.io` against the pinned roots, and refused an unrelated root and a wrong host
name. See [What has not been checked](#what-has-not-been-checked).

It is a port of the [Arduino library](https://github.com/agentruntime-io/edge-arduino) with the same protocol,
constants and behaviour. Documentation: [Devices overview](https://docs.agentruntime.io/devices/overview),
[MicroPython library](https://docs.agentruntime.io/devices/micropython),
[Compatibility and porting](https://docs.agentruntime.io/devices/compatibility-and-porting).

## Install

On a board with network access (after connecting Wi-Fi in the REPL):

```python
import mip
mip.install("github:agentruntime-io/edge-micropython")             # the latest
mip.install("github:agentruntime-io/edge-micropython", version="v0.1.0")
```

From your computer, with the board on USB:

```sh
mpremote mip install github:agentruntime-io/edge-micropython@v0.1.0
```

This puts the package `agentruntime_edge` (five files, about 54 KB of source) in `/lib`. It needs nothing else:
`asyncio`, `ssl` and `ntptime` are built into the ESP32 and Pico W firmware.

On a board short of RAM, compiling the source at import may run out of memory. Use the precompiled package instead:
download `agentruntime_edge-0.1.0-mpy6.zip` from the
[v0.1.0 release](https://github.com/agentruntime-io/edge-micropython/releases/tag/v0.1.0) (about 20 KB of `.mpy`
bytecode files, .mpy version 6, made with mpy-cross 1.24.1; tested on MicroPython 1.24.1 and 1.29.0) and copy its
`agentruntime_edge` folder to `/lib` on the board, for example with `mpremote cp -r agentruntime_edge :/lib/`.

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

asyncio.run(edge.run())                             # connect, reconnect, ping, commands, state
# elsewhere, in your own tasks: await relay.emit("button_pressed", {"count": 1}); relay.report({"relay": True})
```

Connect Wi-Fi before `edge.run()`: the network is the application's job. A workflow step then calls the `devices`
tools: `device_command` with `set_relay {"on": true}` switches the relay and returns the device's answer; a device
trigger on `button_pressed` starts a workflow.

## What the library does for you

- Builds the capability document from `device()`, `command()`, `event()` and `state()`, checks it against the
  platform's rules before connecting (names, counts, classes, sizes; schemas only need to be JSON objects, the server
  validates them fully), and sends it in `hello`.
- Runs commands in its own task and answers each with `ack`. A repeated command id (a retry) gets the first answer
  and the handler does not run again; the last 32 ids per device are remembered. A command whose `ttl_ms` has passed
  is refused with `expired` and not run. Handlers may be plain or `async` functions.
- Gives every event a unique key unless you pass one, and keeps to 10 events per second (burst 50). `emit()` returns
  `False` when an event is not sent; `edge.last_error` says why (`not_connected`, `not_accepted`, `unknown_event`,
  `rate_limited`, `too_large`).
- Sends state at most once a second per device (the latest wins) and again after every reconnect.
- Applies a desired state set in the cloud through your `on_desired` handler, then reports the state, and answers
  `welcome.recheck` from the remembered command ids.
- Reconnects after any drop with exponential backoff and jitter, 1 to 60 seconds. After `rotated` or `replaced` it
  waits at least 30 seconds. After `revoked`, `run()` returns; call `set_key()` with a new secret and `run()` again.
- Verifies the server certificate against two pinned roots (`agentruntime_edge/tls.py`). MicroPython's ESP32 and
  Pico W builds check certificate dates, so when the clock looks unset (before 2025) the library sets it with
  `ntptime` before connecting, and carries on (and retries with backoff) if NTP fails.
- Skips incoming messages over 16 KB (`Edge(max_frame=…)` to change) without dropping the connection.

Make physical commands idempotent (set on or off, never toggle): if the connection drops after a command is sent,
the platform cannot know whether it ran, and a retry must be harmless.

## API

| Call | |
|---|---|
| `Edge(key, host="router.agentruntime.io", port=443, path="/v1/edge/connect", tls=True, cadata=None, fw=None, max_frame=16384)` | `tls=False` only for the local conformance server; `cadata` (PEM) replaces the pinned roots |
| `edge.device(key, name=None)` → `Resource` | Declare a device (keys match `^[a-z][a-z0-9_]{0,62}$`) |
| `@r.command(name, input_schema=None, cls="final", description=None)` | Decorator; or `r.command(name, schema, cls, handler=fn)`. `cls`: `read_only`, `undoable` or `final`. The handler gets the arguments (a dict) and returns a dict (or `None`); raise to fail with the exception text as the error |
| `r.event(name, payload_schema={"type": "object"}, description=None)` | |
| `r.state(state_schema)` | Schemas are dicts or JSON strings |
| `await r.emit(event, payload=None, key=None)`, `r.emit_nowait(…)` | Send an event; `True` when sent |
| `r.report(state)` | Report the current state (a dict) |
| `@r.on_desired` | `fn(desired)` gets only the keys to set. Return `None` when applied (the last state with those keys set is reported), a dict to report as the state, or `False` when not applied. Runs after every welcome and change: make it idempotent |
| `await edge.run()`, `edge.start()` (a task), `edge.stop()` | Run the connection |
| `edge.ready`, `edge.stopped`, `edge.accepted(device, command=None)`, `edge.pending(…)` | Connection and approval state |
| `edge.on_status = fn(status, detail)`, `edge.log = fn(line)`, `edge.last_error`, `edge.endpoint_id` | Diagnostics. Status values are the constants `CONNECTING`, `CONNECTED`, `READY`, `DISCONNECTED`, `UNAUTHORIZED`, `UNAVAILABLE`, `REVOKED`, `INVALID_CAPABILITIES`, `SERVER_ERROR` |
| `edge.set_key(key)`, `edge.capability_document()`, `edge.validate()` | |

New or changed commands after the first connection wait for an admin's approval in the Console; until then
`edge.pending("relay1", "set_relay")` is true and the platform does not send that command.

## Conformance server

The conformance server lives in the Arduino library's repository
([`conformance/`](https://github.com/agentruntime-io/edge-arduino/tree/main/conformance), Go). It plays the platform on
your desk and runs the ten checks of the compatibility checklist. To run it against this library on the MicroPython
unix port, with both repositories side by side:

```sh
git clone https://github.com/agentruntime-io/edge-arduino ../edge-arduino
scripts/run-conformance.sh                       # quick run, about a minute (needs Go and micropython on PATH)
MICROPYTHON=python3 scripts/run-conformance.sh   # the same on CPython
```

To test a board against it: `go run . -quick -addr 0.0.0.0:8787` in `conformance/`, then set `TEST_SERVER` in the
example to your computer's address. The key `are_ep_conformance_localtest` is a fixed test value for the local server
only; it is not an AgentRuntime key and works nowhere else. Type `b` and Enter in the REPL console for the burst.

## Tests

```sh
scripts/run-tests.sh            # unit tests of the core and the WebSocket framing on CPython and the unix port
scripts/run-conformance.sh      # the library over real sockets against the conformance server
```

To build the unix port: clone [micropython](https://github.com/micropython/micropython) at v1.24.1 or newer, then
`make -C mpy-cross && make -C ports/unix submodules && make -C ports/unix`.

## What has not been checked

- Nothing has run on an ESP32 or a Pico W yet: memory use (TLS plus the heap on an ESP32 without PSRAM), TLS inside
  asyncio on those ports, `ntptime` at boot, and the example's pins and button are untested.
- The full one-hour conformance soak, and the live validation case against `router.agentruntime.io` with a real
  endpoint, have not been run.
- MQTT transport (planned as a second transport class) is not built yet.

## Porting

[PORTING.md](PORTING.md) has the constants table shared with the Arduino library and how this port is laid out. The
protocol itself is described in the Arduino library's
[PORTING.md](https://github.com/agentruntime-io/edge-arduino/blob/main/PORTING.md).

## License

MIT, see [LICENSE](LICENSE).
