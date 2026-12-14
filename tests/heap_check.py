# Heap use of the library on the MicroPython unix port (gc.mem_alloc() after gc.collect()): after the import, and
# after the connection is ready, with the demo device (one resource, one command, one event, state) and no
# persistent store. Start a server first: tests/compact_relay.py for the compact codec, the conformance server
# (edge-arduino conformance/, -quick) for JSON.
#   micropython tests/heap_check.py [--codec compact|json] [--port 8793] [--key are_ep_conformance_localtest]
# (Without --codec: the library's default, compact.)
# Prints: import <bytes> connected <bytes>, both relative to the heap after "import asyncio, gc".
import sys

sys.path.insert(0, ".")

import gc
import asyncio

gc.collect()
BASE = gc.mem_alloc()


def arg(name, default):
    a = sys.argv
    for i in range(len(a) - 1):
        if a[i] == name:
            return a[i + 1]
    return default


from agentruntime_edge import Edge, READY  # noqa: E402

gc.collect()
IMPORTED = gc.mem_alloc() - BASE


async def main():
    codec = arg("--codec", None)
    kw = {"codec": codec} if codec else {}  # 0.2.0 (JSON only) has no codec argument
    edge = Edge(arg("--key", "are_ep_conformance_localtest"), host="127.0.0.1", port=int(arg("--port", "8793")),
                tls=False, store=False, **kw)
    relay = edge.device("relay1", "Living room switch")

    @relay.command("set_relay", {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"]},
                   "undoable")
    def set_relay(args):
        return {"relay": args["on"]}

    relay.event("button_pressed", {"type": "object", "properties": {"count": {"type": "integer"}}})
    relay.state({"type": "object", "properties": {"relay": {"type": "boolean"}}})
    ready = []
    edge.on_status = lambda s, d: ready.append(1) if s == READY else None
    edge.start()
    for _ in range(400):
        if ready:
            break
        await asyncio.sleep(0.025)
    await asyncio.sleep(0.5)
    gc.collect()
    connected = gc.mem_alloc() - BASE
    print("codec %s: import %d connected %d (ready %s)" % (codec, IMPORTED, connected, bool(ready)))
    edge.stop()
    await asyncio.sleep(0.1)


asyncio.run(main())
