# AgentRuntime Edge demo for ESP32 and Raspberry Pi Pico W / Pico 2 W: a relay that workflows and agents can switch,
# and a button whose presses start workflows.
#   command set_relay {on}   (class undoable; sets, never toggles, so a repeated command is harmless)
#   event   button_pressed   (the library gives every event a unique key)
#   state   {relay}
# Copy it to the board as main.py after installing the library (see README). Type b and Enter in the REPL console to
# send a burst of 100 events (the library lets 50 through, then 10 per second) for the conformance test.
import sys
import time

import asyncio
import network
from machine import Pin

from agentruntime_edge import Edge, READY, ok

WIFI_SSID = "your-wifi"
WIFI_PASS = "your-password"
# Console > Devices > Add endpoint shows the key once: paste it here.
EDGE_KEY = "are_…"
TEST_SERVER = None  # "192.168.1.10" to use the conformance server on your computer (port 8787, no TLS)

if sys.platform == "rp2":  # Pico W / Pico 2 W: relay on GP15, button on GP14 to GND
    RELAY_PIN, BUTTON_PIN = 15, 14
else:  # ESP32: relay on GPIO 26, button on GPIO 4 to GND
    RELAY_PIN, BUTTON_PIN = 26, 4

relay_pin = Pin(RELAY_PIN, Pin.OUT, value=0)
button = Pin(BUTTON_PIN, Pin.IN, Pin.PULL_UP)


def connect_wifi():
    # Wi-Fi is the application's job; the library starts once the network is up.
    wlan = network.WLAN(network.STA_IF)
    wlan.active(True)
    if not wlan.isconnected():
        wlan.connect(WIFI_SSID, WIFI_PASS)
        for _ in range(300):
            if wlan.isconnected():
                break
            time.sleep_ms(100)
    print("wifi:", wlan.ifconfig() if wlan.isconnected() else "not connected")


connect_wifi()
if TEST_SERVER:
    # The conformance server speaks JSON for now (its compact mode comes later).
    edge = Edge("are_ep_conformance_localtest", host=TEST_SERVER, port=8787, tls=False, codec="json")
else:
    # router.agentruntime.io:443, TLS with pinned roots, compact frames; sets the clock with NTP if unset
    edge = Edge(EDGE_KEY)
edge.on_status = lambda s, detail: print("edge:", s, detail)
relay = edge.device("relay1", "Living room switch")


@relay.command(
    "set_relay",
    {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"], "additionalProperties": False},
    "undoable",
    description="Turn the relay on or off",
)
def set_relay(args):
    relay_pin.value(1 if args["on"] else 0)  # set, never toggle
    relay.report({"relay": args["on"]})
    return {"relay": args["on"]}  # raise an exception to fail the command


# persistent: written to flash before emit() returns "persisted", kept across a power cut until the platform acks it
relay.event("button_pressed", {"type": "object", "properties": {"count": {"type": "integer"}}},
            durability="persistent", fallback="ram")
relay.state({"type": "object", "properties": {"relay": {"type": "boolean"}}})


@relay.on_desired
def apply(desired):
    if "relay" in desired:
        relay_pin.value(1 if desired["relay"] else 0)  # the library then reports the state


async def watch_button():
    presses, last = 0, 1
    while True:
        now = button.value()
        if last == 1 and now == 0:
            presses += 1
            out = await relay.emit("button_pressed", {"count": presses})
            if not ok(out):
                print("button event not kept:", out)
        last = now
        await asyncio.sleep_ms(20)  # also debounces the button


async def watch_console():
    # b + Enter in the REPL console emits a burst of 100 events.
    reader = asyncio.StreamReader(sys.stdin)
    while True:
        line = await reader.readline()
        if line.strip() == b"b" or line.strip() == "b":
            kept = sum(1 for _ in range(100) if ok(relay.emit_nowait("button_pressed")))
            print("burst: %d of 100 kept (%s)" % (kept, edge.last_error))


async def main():
    relay.report({"relay": bool(relay_pin.value())})
    edge.start()  # connect, reconnect, heartbeat, commands, state
    asyncio.create_task(watch_button())
    try:
        asyncio.create_task(watch_console())
    except Exception:
        pass
    while not edge.stopped:
        await asyncio.sleep(1)
    print("edge stopped:", edge.last_error)


asyncio.run(main())
