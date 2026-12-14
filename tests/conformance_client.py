# The demo device (relay + button + state) on a desktop, for the conformance server in edge-arduino (conformance/).
# Runs on the MicroPython unix port (and on CPython):
#   micropython tests/conformance_client.py [--host 127.0.0.1] [--port 8787] [--key are_ep_conformance_localtest]
#                                           [--tls-ca ca.pem]   (wss://: the server runs with -tls-cert/-tls-key)
#                                           [--codec json|compact]   (default json)
#                                           [--compact-checks]       (adds resource types: echo, mixed, big; C1-C11)
#                                           [--profile N] [--profile-hash HEX] [--max-rx N]
#                                           [--reliability --store DIR ...]  (runs tests/reliability_client.py)
# The flags are the ones the conformance server adds (edge-arduino PORTING.md, "Client flags"); unknown flags are
# ignored. --profile 901 and 902 use the server's test profiles (tests/conformance/profile_90N.json, copied from
# edge-arduino conformance/; the hash is the first 8 bytes of SHA-256 of the file); any other number sends that
# number with profile 901's table, which the server refuses unknown_profile.
# After every welcome it reports its state and presses the button once; it applies a desired relay state; after the
# first welcome it also emits a burst of 100 events as fast as it can, yielding to the connection between them (the
# library sends 50 at once, then 10 per second, within the window of 8 unacked; the rest are refused rejected_rate). It exits after a
# "revoked" close, or after --seconds.
import sys

if "--reliability" in sys.argv:  # the server starts one command line; the reliability device is a separate script
    _p = (__file__.rsplit("/", 1)[0] if "/" in __file__ else ".") + "/reliability_client.py"
    with open(_p) as _f:
        exec(_f.read(), {"__name__": "__main__", "__file__": _p})
    sys.exit(0)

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


def test_profile(n, hash_hex):
    """(profile, table) for --profile N: the server's test profile 901 or 902 (its table and file hash), any other
    number with profile 901's table (refused unknown_profile); --profile-hash replaces the hash."""
    import json
    from hashlib import sha256
    from binascii import hexlify

    d = __file__.rsplit("/", 1)[0] if "/" in __file__ else "."
    with open("%s/conformance/profile_%d.json" % (d, n if n in (901, 902) else 901), "rb") as f:
        raw = f.read()
    table = json.loads(raw)
    h = hexlify(sha256(raw.replace(b"\r\n", b"\n")).digest()[:8]).decode()
    if n not in (901, 902) or hash_hex:
        table.pop("profile", None)  # the table stands for another number or hash on purpose
    return (n, 1, hash_hex or h), table


def add_types(edge, say):
    """Resource types (--compact-checks): echo returns its args (every field type of profile 901; b is required),
    mixed answers declared and undeclared result fields, big answers a result larger than any frame."""
    t = edge.device("types", "Codec checks")
    scalars = {"b": "boolean", "i": "integer", "i8": "integer", "i16": "integer", "i32": "integer", "i64": "integer",
               "u": "integer", "u8": "integer", "u16": "integer", "u32": "integer", "u64": "integer", "f": "number",
               "f32": "number", "f64": "number", "s": "string", "by": "string", "e": "string"}
    props = {}
    for k in scalars:
        props[k] = {"type": scalars[k]}
    props["arr"] = {"type": "array", "items": {"type": "integer"}}
    props["obj"] = {"type": "object", "properties": {"x": {"type": "integer"}, "label": {"type": "string"}}}
    props["any"] = {}

    @t.command("echo", {"type": "object", "properties": props, "required": ["b"]}, "read_only")
    def echo(args):
        return args

    @t.command("mixed", {"type": "object"}, "read_only")
    def mixed(args):
        return {"n": 1, "note": "mixed"}

    @t.command("big", {"type": "object", "properties": {"bytes": {"type": "integer"}}, "required": ["bytes"]},
               "read_only")
    def big(args):
        say("big %d" % args["bytes"])
        return {"data": "x" * args["bytes"]}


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
    kw = {"codec": arg("--codec", "json")}
    if arg("--max-rx", None):
        kw["max_rx"] = int(arg("--max-rx", "0"))
    if arg("--profile", None):
        kw["profile"], kw["table"] = test_profile(int(arg("--profile", "0")), arg("--profile-hash", None))
    edge = Edge(key, host=host, port=port, tls=bool(ca), cadata=cadata, fw="micropython-demo-1.0", **kw)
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

    if "--compact-checks" in sys.argv:
        add_types(edge, say)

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
