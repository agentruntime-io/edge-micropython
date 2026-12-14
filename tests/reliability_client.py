# The test device of the conformance server's -reliability mode (checks RC1-RC10 of the Edge reliability spec), on the
# MicroPython unix port (and CPython). It is the same device as edge-arduino's host client --reliability:
#   resource "rel": pulse (final, confirmed: journal-tracked, counts its executions), count (read_only), slow (undoable,
#   async), level (undoable, desired_state), emit_test, status, store_fault, gen, restart, factory_reset, resolver;
#   events tick (ram), note (ram, drop_newest), door (persistent), alarm (persistent, fallback ram, drop_newest).
# It keeps its journal and outbox in --store DIR and its test state (execution counts, began/did marks for the
# resolver, the resolver mode) in DIR.state, so a restart keeps both, like flash. scripts/run-conformance.sh starts it
# again whenever it exits with a code other than 0: a crash at a fault point is exit 137 (the process is killed), the
# restart command exits 3, a factory reset 4 (the store is wiped after the ack went out).
# Faults: a command's args may carry "fault": "<point>:<crash|drop>" (boundaries 3-7, spec 12.1);
# EDGE_TEST_FAULT=<point>:<kind> arms the first journal-tracked command of the process the same way.
#   micropython tests/reliability_client.py --store build/rel-store [--host 127.0.0.1] [--port 8787]
#                                           [--key are_ep_conformance_localtest] [--tls-ca ca.pem] [--seconds 3000]
#                                           [--codec json|compact]  (default json: the server's compact mode comes later)
import sys

sys.path.insert(0, __file__.rsplit("/", 2)[0] if "/" in __file__ else "..")
sys.path.insert(0, ".")

import asyncio
import json
import os

from agentruntime_edge import Edge, FileStore, ok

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


class TestStore(FileStore):
    """The file store, with writes that can be made to fail (store_fault)."""

    fail_writes = False

    def write(self, name, text):
        if self.fail_writes:
            return False
        return FileStore.write(self, name, text)


class TestState:
    def __init__(self, path):
        self.path = path
        try:
            with open(path) as f:
                self.d = json.loads(f.read())
        except Exception:
            self.d = {}

    def save(self):
        with open(self.path + ".tmp", "w") as f:
            f.write(json.dumps(self.d))
        try:
            os.remove(self.path)
        except OSError:
            pass
        os.rename(self.path + ".tmp", self.path)

    def count(self, k):
        return self.d.get("counts", {}).get(k, 0)

    def bump(self, k):
        self.d.setdefault("counts", {})[k] = self.count(k) + 1
        self.save()

    def has(self, lst, cid):
        return cid in self.d.get(lst, [])

    def add(self, lst, cid):
        self.d.setdefault(lst, []).append(cid)
        self.save()


def crash():
    sys.stdout.flush() if hasattr(sys.stdout, "flush") else None
    try:
        os.system("kill -9 $PPID")  # a real crash: no cleanup, exit 137
    except Exception:
        pass
    sys.exit(137)


async def main():
    host = arg("--host", "127.0.0.1")
    port = int(arg("--port", "8787"))
    key = arg("--key", "are_ep_conformance_localtest")
    seconds = int(arg("--seconds", "3000"))
    d = arg("--store", "build/rel-store")
    ca = arg("--tls-ca", None)
    cadata = None
    if ca:
        with open(ca) as f:
            cadata = f.read()
    st = TestState(d + ".state")
    store = TestStore(d)
    edge = Edge(key, host=host, port=port, tls=bool(ca), cadata=cadata, fw="micropython-reliability-1.0", store=store,
                journal_slots=4, outbox_ram=32, outbox_ram_bytes=8 * 1024, outbox_persistent=16,
                codec=arg("--codec", "json"))
    t0 = ticks_ms()

    def say(line):
        print("[client %7.1fs] %s" % (ticks_diff(ticks_ms(), t0) / 1000, line))

    edge.log = say
    edge.on_status = lambda s, detail: say("status %s %s" % (s, detail))
    env_fault = arg("--fault", None)
    if not env_fault and hasattr(os, "getenv"):
        env_fault = os.getenv("EDGE_TEST_FAULT")
    state = {"exit": -1, "tick_ms": 0, "door_ms": 0, "last_tick": 0, "last_door": 0, "current": "",
             "env_fault": env_fault}
    rel = edge.device("rel", "Reliability test device")

    @rel.command("pulse", {"type": "object", "properties": {"fault": {"type": "string"}, "level": {}}}, "final",
                 description="Counts one execution", delivery="confirmed")
    def pulse(args):
        cid = state["current"]
        st.add("began", cid)
        st.bump("pulse")  # the action: one persistent count per execution
        st.add("did", cid)
        return {"pulses": st.count("pulse")}

    @rel.command("count", {"type": "object"}, "read_only")
    def count(args):
        return {"pulse": st.count("pulse"), "slow": st.count("slow"), "level": st.count("level")}

    @rel.command("slow", {"type": "object", "properties": {"ms": {"type": "integer"}}}, "undoable")
    async def slow(args):
        ms = args.get("ms") or 0
        await asyncio.sleep(ms / 1000)  # the connection keeps running meanwhile (frames, a reconnect)
        st.bump("slow")
        return {"slept_ms": ms}

    @rel.command("level", {"type": "object", "properties": {"level": {"type": "integer"}}}, "undoable",
                 delivery="desired_state")
    def level(args):
        st.bump("level")
        return {"level": args.get("level")}

    @rel.command("emit_test", {"type": "object", "properties": {"event": {"type": "string"}, "n": {"type": "integer"},
                                                                "bytes": {"type": "integer"}, "pump": {"type": "boolean"}},
                               "required": ["event"]}, "undoable")
    async def emit_test(args):
        ev = args.get("event") or ""
        n = args.get("n") or 1
        pad = "x" * (args.get("bytes") or 0)
        outcomes = {}
        for i in range(n):
            p = {"i": i}
            if pad:
                p["pad"] = pad
            o = rel.emit_nowait(ev, p)
            outcomes[o] = outcomes.get(o, 0) + 1
            if args.get("pump"):
                await asyncio.sleep(0.002)  # keep the network going; no other command runs meanwhile
        return {"outcomes": outcomes}

    @rel.command("status", {"type": "object"}, "read_only")
    def status(args):
        ob = edge._outbox
        return {"storage": edge.storage_health(), "boot": edge.boot, "generation": edge.generation,
                "outbox_ram": ob.n_ram, "outbox_persistent": ob.n_pers, "budget_left": edge._budget.left(),
                "journal_id": edge._journal.id if edge._journal is not None else ""}

    @rel.command("store_fault", {"type": "object", "properties": {"fail": {"type": "boolean"}}}, "undoable")
    def store_fault(args):
        store.fail_writes = bool(args.get("fail"))
        return {"fail": store.fail_writes}

    @rel.command("gen", {"type": "object", "properties": {"tick_ms": {"type": "integer"},
                                                          "door_ms": {"type": "integer"}}}, "undoable")
    def gen(args):
        state["tick_ms"] = args.get("tick_ms") or 0
        state["door_ms"] = args.get("door_ms") or 0
        state["last_tick"] = state["last_door"] = ticks_ms()
        return {"tick_ms": state["tick_ms"], "door_ms": state["door_ms"]}

    @rel.command("restart", {"type": "object"}, "undoable")
    def restart(args):
        state["exit"] = 3
        return {}

    @rel.command("factory_reset", {"type": "object"}, "final")
    def factory_reset(args):
        state["exit"] = 4  # the store is wiped after the ack has gone out
        return {}

    @rel.command("resolver", {"type": "object", "properties": {"mode": {"type": "string"}}}, "undoable")
    def resolver(args):
        st.d["resolver"] = args.get("mode") or "off"
        st.save()
        return {"mode": st.d["resolver"]}

    rel.event("tick")
    rel.event("note", overflow="drop_newest")
    rel.event("door", durability="persistent")
    rel.event("alarm", durability="persistent", fallback="ram", overflow="drop_newest")

    # The resolver (RC1 variant): the test state says whether the action began and finished.
    if st.d.get("resolver") == "counter":

        @edge.on_interrupted
        def resolve(info):
            if st.has("did", info["id"]):
                return {"resolved_by": "counter"}
            if st.has("began", info["id"]):
                raise ValueError("partial")
            raise ValueError("not_started")

    # Fault hook (12.1): boundaries 3-7.
    def fault(point, frame):
        state["current"] = frame.get("id") or ""
        args = frame.get("args")
        f = args.get("fault") if isinstance(args, dict) else None
        if not f and state["env_fault"] and frame.get("journal") is True:
            f = state["env_fault"]
            if point == 7:
                state["env_fault"] = None  # the first journal-tracked command only
        if not f:
            return False
        try:
            if int(f.split(":")[0]) != point:
                return False
        except ValueError:
            return False
        is_crash = "crash" in f
        say("fault %s at boundary %d of %s" % ("crash" if is_crash else "drop", point, state["current"]))
        if is_crash:
            crash()
        return True

    edge.test_fault = fault
    task = edge.start()
    await asyncio.sleep(0)
    say("boot %d, generation %d, journal %s" % (edge.boot, edge.generation,
                                                  edge._journal.id if edge._journal is not None else "-"))
    start = ticks_ms()
    while not edge.stopped:
        now = ticks_ms()
        if state["tick_ms"] and ticks_diff(now, state["last_tick"]) >= state["tick_ms"]:
            state["last_tick"] = now
            rel.emit_nowait("tick")
        if state["door_ms"] and ticks_diff(now, state["last_door"]) >= state["door_ms"]:
            state["last_door"] = now
            rel.emit_nowait("door")
        if state["exit"] >= 0:
            await asyncio.sleep(0.1)  # let the ack go out
            code = state["exit"]
            edge.stop()
            if code == 4:
                store.wipe()
                say("factory reset: store wiped")
            say("restarting (exit %d)" % code)
            sys.exit(code)
        if ticks_diff(ticks_ms(), start) > seconds * 1000:
            say("stopped: time limit")
            break
        await asyncio.sleep(0.005)
    else:
        say("stopped: %s" % edge.last_error)
    edge.stop()
    try:
        await task
    except Exception:
        pass


asyncio.run(main())
