# The demo device (relay + button + state) on a desktop, for the conformance server in edge-arduino (conformance/).
# Runs on the MicroPython unix port (and on CPython):
#   micropython tests/conformance_client.py [--host 127.0.0.1] [--port 8787] [--key are_ep_conformance_localtest]
#                                           [--tls-ca ca.pem]   (wss://: the server runs with -tls-cert/-tls-key)
#                                           [--codec json|compact]  (default json: the server's compact mode comes later)
# After every welcome it reports its state and presses the button once; it applies a desired relay state; after the
# first welcome it also emits a burst of 100 events as fast as it can, yielding to the connection between them (the
# library sends 50 at once, then 10 per second, within the window of 8 unacked; the rest are refused rejected_rate). It exits after a
# "revoked" close, or after --seconds.
import sys

sys.path.insert(0, __file__.rsplit("/", 2)[0] if "/" in __file__ else "..")
sys.path.insert(0, ".")

import asyncio
from agentruntime_edge import Edge, READY, ok

try:
    from time import ticks_ms, ticks_diff
except ImportError:
    import time

    def ticks_ms():
        return int(time.monotonic() * 1000)

    def ticks_diff(a, b):
        return a - b


def arg(name, default):
    a = sys.argv
    for i in range(len(a) - 1):
        if a[i] == name:
            return a[i + 1]
    return default


async def main():
    host = arg("--host", "127.0.0.1")
    port = int(arg("--port", "8787"))
    key = arg("--key", "are_ep_conformance_localtest")
    seconds = int(arg("--seconds", "4000"))
    burst = "--no-burst" not in sys.argv

    ca = arg("--tls-ca", None)  # PEM of the CA that signed the server's -tls-cert: test over wss://
    cadata = None
    if ca:
        with open(ca) as f:
            cadata = f.read()
    edge = Edge(key, host=host, port=port, tls=bool(ca), cadata=cadata, fw="micropython-demo-1.0",
                codec=arg("--codec", "json"))
    t0 = ticks_ms()

    def say(line):
        print("[client %7.1fs] %s" % (ticks_diff(ticks_ms(), t0) / 1000, line))

    edge.log = say
    say("%s %s, %s" % (sys.implementation.name, sys.version, "wss" if ca else "ws"))
    relay = edge.device("relay1", "Living room switch")
    st = {"on": False, "presses": 0, "welcomed": False}

    @relay.command(
        "set_relay",
        {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"], "additionalProperties": False},
        "undoable",
        description="Turn the relay on or off",
    )
    def set_relay(args):
        st["on"] = bool(args["on"])  # set, not toggle: safe to repeat
        say("set_relay on=%s" % st["on"])
        return {"relay": st["on"]}

    relay.event("button_pressed", {"type": "object", "properties": {"count": {"type": "integer"}}})
    relay.state({"type": "object", "properties": {"relay": {"type": "boolean"}}})

    @relay.on_desired
    def apply(desired):
        if isinstance(desired.get("relay"), bool):
            st["on"] = desired["relay"]  # apply; the library then reports it
        say("desired relay=%s" % st["on"])

    def on_status(s, detail):
        say("status %s %s" % (s, detail))
        if s == READY:
            st["welcomed"] = True

    edge.on_status = on_status
    task = edge.start()
    start = ticks_ms()
    burst_done = not burst
    while not edge.stopped and ticks_diff(ticks_ms(), start) < seconds * 1000:
        if st["welcomed"]:
            st["welcomed"] = False
            relay.report({"relay": st["on"]})
            st["presses"] += 1
            await relay.emit("button_pressed", {"count": st["presses"]})
            if not burst_done:
                burst_done = True
                sent = 0
                outcomes = {}
                for _ in range(100):
                    st["presses"] += 1
                    o = relay.emit_nowait("button_pressed", {"count": st["presses"]})
                    outcomes[o] = outcomes.get(o, 0) + 1
                    if ok(o):
                        sent += 1
                    await asyncio.sleep(0.002)  # let the connection send and take acks
                say("burst: %d of 100 events kept %s" % (sent, outcomes))
        await asyncio.sleep(0.005)
    say("stopped: %s" % (edge.last_error if edge.stopped else "time limit"))
    edge.stop()
    try:
        await task
    except Exception:
        pass


asyncio.run(main())
