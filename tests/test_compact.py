# The protocol core in compact mode, end to end against a relay-side codec session: hello (dynamic description and
# profile), welcome, commands with command keys, acks, stages, refusals, events and event_ack, recheck answers, state,
# desired state, the heartbeat, and the profile checks (declarations, payloads and results against the table).
# Run from the repository root on both interpreters:
#   python tests/test_compact.py
#   micropython tests/test_compact.py
import sys

sys.path.insert(0, ".")
sys.path.insert(0, "tests")

import asyncio
import json

from agentruntime_edge import core
import relaycodec as cc
from agentruntime_edge.core import Core

clock = [100000]
core.ticks_ms = lambda: clock[0]

with open("tests/vectors/compact_frames.json") as _f:
    VEC = json.load(_f)
PROFILE_TABLE = VEC["tables"]["profile"]
PROFILE = (1042, 3, bytes.fromhex("924d33601fda955e") if hasattr(bytes, "fromhex") else "924d33601fda955e")


def advance(ms):
    clock[0] += ms


def run(coro):
    return asyncio.run(coro)


class Relay:
    """The relay's end: decodes what the board sends (bytes only) and encodes what it sends the board."""

    def __init__(self):
        self.s = cc.Session()
        self.frames = []

    def __call__(self, data):
        assert isinstance(data, (bytes, bytearray)), "compact sessions send binary messages"
        self.frames.append(self.s.decode(data))
        return True

    def take(self, typ=None):
        f = self.frames
        self.frames = []
        return [x for x in f if typ is None or x["type"] == typ]

    def send(self, e, m):
        for f in self.s.encode(m):
            e._on_message(bytes(f))


def doc_order(text, names):
    # The order in which names appear as keys in the document text (an order-keeping read, as the relay does).
    return sorted(names, key=lambda n: text.index('"%s":' % n))


def make(profile=False, ready=True, **kw):
    if profile:
        e = Core("are_ep_test", profile=PROFILE, table=PROFILE_TABLE, **kw)
    else:
        e = Core("are_ep_test", **kw)
    r = e.device("relay1", "Living room switch")
    calls = []

    @r.command("set_relay", {"type": "object"}, "undoable")
    def set_relay(args):
        calls.append(args)
        return {"relay": args["on"]} if "bad" not in args else {"relay": 3}

    if not profile:

        @r.command("configure", None, "final")
        def configure(args):
            calls.append(args)
            return {"ok": True}

    r.event("button_pressed")
    r.state({"type": "object"})
    rel = Relay()
    if ready:
        connect(e, rel)
    return e, r, rel, calls


def connect(e, rel, epoch=41, generation=1, **extra):
    if e._phase == core._IDLE:
        e._begin()
    assert e._start_attempt(), e.last_error
    e._on_open(rel)
    hello = rel.take()[0]
    assert hello["type"] == "hello"
    if "profile" in hello:
        rel.s.set_table(PROFILE_TABLE)
    else:
        caps = hello["capabilities"]
        text = e.capability_document()
        rs = []
        for r in caps["resources"]:
            rs.append((r["key"], doc_order(text, list(r.get("commands") or {})),
                       doc_order(text, list(r.get("events") or {}))))
        rel.s.set_table(cc.dynamic_table(rs))
    w = {"v": 2, "type": "welcome", "endpoint_id": "", "epoch": epoch, "generation": generation,
         "heartbeat_s": 120, "queued": 0, "accepted": {"relay1": ["set_relay", "configure"]}, "pending": {},
         "limits": {"events_per_s": 10, "event_burst": 50, "replay_per_s": 20, "replay_burst": 50,
                    "event_window": 8}}
    w.update(extra)
    rel.send(e, w)
    assert e.ready
    return hello


def cmd(cid, seq, command="set_relay", args=None, epoch=41, **extra):
    d = {"v": 2, "type": "command", "id": cid, "seq": seq, "epoch": epoch, "resource": "relay1",
         "command": command, "args": {"on": True} if args is None else args, "ttl_ms": 10000}
    d.update(extra)
    return d


# ---------------------------------------------------------------------------------------------------------------


def test_hello_dynamic():
    e, r, rel, _ = make(ready=False)
    e._begin()
    e._start_attempt()
    e._on_open(rel)
    h = rel.take()[0]
    assert h["capabilities"] == json.loads(e.capability_document())
    assert h["heartbeat_s"] == 0 and h["max_rx"] == 4096 and h["fw"].startswith("edge-micropython/")
    assert h["device"]["outbox"] == {"ram": 32, "persistent": 0} and h["device"]["features"] == []
    # The board's own numbering is the document's order.
    t = e._wire_table()  # the declarations themselves, in declaration order
    assert [c.name for c in t[0]._commands] == ["set_relay", "configure"] and t[0]._events[0].name == "button_pressed"


def test_hello_profile_is_small():
    e, r, rel, _ = make(profile=True, ready=False)
    assert e.validate() == ""
    e._begin()
    e._start_attempt()
    sent = []
    e._on_open(lambda d: sent.append(d) or True)
    h = rel.s.decode(sent[0])
    assert h["profile"] == {"number": 1042, "version": 3, "hash": "924d33601fda955e"} and "capabilities" not in h
    assert len(sent[0]) < 120, len(sent[0])  # about 95 B with the RAM store (spec 3.5.1)


def test_command_ack_by_command_key():
    e, r, rel, calls = make()
    rel.send(e, cmd("cmd_9fK2mQ7xR4tY8wZ1aB3c", 1287))
    run(e._service())
    a = rel.take()
    assert a == [{"v": 2, "type": "ack", "id": "cmd_9fK2mQ7xR4tY8wZ1aB3c", "seq": 1287, "status": "done",
                  "replayed": False, "result": {"relay": True}}], a
    # A re-dispatch (new attempt, same command) is recognised by its key: the first answer, replayed.
    rel.send(e, cmd("cmd_9fK2mQ7xR4tY8wZ1aB3c", 1290))
    run(e._service())
    a = rel.take()[0]
    assert a["replayed"] is True and a["seq"] == 1290 and len(calls) == 1
    # Dynamic mode: text-keyed args, any shape.
    rel.send(e, cmd("cmd_cfg", 1291, command="configure", args={"label": "porch", "levels": [1, 2]}))
    run(e._service())
    assert calls[-1] == {"label": "porch", "levels": [1, 2]} and rel.take()[0]["result"] == {"ok": True}


def test_refusals_and_stages():
    e, r, rel, calls = make()
    rel.send(e, cmd("cmd_old", 1, epoch=40))  # another session's epoch
    run(e._service())
    f = rel.take()[0]
    assert f["type"] == "error" and f["code"] == "stale_session" and f["id"] == "cmd_old"
    rel.send(e, cmd("cmd_exp", 2, ttl_ms=0))
    run(e._service())
    assert rel.take()[0]["code"] == "expired"
    # A full queue answers busy at once.
    for i in range(17):
        rel.send(e, cmd("cmd_q%d" % i, 10 + i))
    busy = rel.take()
    assert busy == [{"v": 2, "type": "ack", "id": "cmd_q16", "seq": 26, "status": "failed", "replayed": False,
                     "error": "busy"}], busy
    run(e._service())
    assert len(rel.take("ack")) == 16


def test_events_ack_and_state():
    e, r, rel, _ = make()
    assert r.emit_nowait("button_pressed", {"count": 3}) == core.BUFFERED_VOLATILE
    ev = rel.take()
    assert len(ev) == 1 and ev[0]["type"] == "event" and ev[0]["payload"] == {"count": 3}
    assert ev[0]["age_ms"] == 0 and ev[0]["id"] == "1.%d.1" % e.boot  # a live record: generation 1, this boot
    rel.send(e, {"v": 2, "type": "event_ack", "ids": [ev[0]["id"]]})
    assert e._outbox.recs == []
    r.report({"relay": True})
    st = rel.take()[0]
    assert st["type"] == "state" and st["state"] == {"relay": True} and st["sseq"] == 1
    rel.send(e, {"v": 2, "type": "desired", "resource": "relay1", "state": {"relay": False}})
    got = []
    r.on_desired(lambda d: got.append(d))
    advance(2000)
    run(e._service())
    assert got == [{"relay": False}] and rel.take()[0]["state"] == {"relay": False}
    # A transient refusal of a record (by its id) keeps it; any other error drops it.
    r.emit_nowait("button_pressed", {"count": 4})
    rid = rel.take()[0]["id"]
    rel.send(e, {"v": 2, "type": "error", "id": rid, "code": "invalid_payload"})
    assert e._outbox.recs == []


def test_recheck_answered_by_key():
    e, r, rel, _ = make()
    rel.send(e, cmd("cmd_done", 5))
    run(e._service())
    rel.take()
    rel.send(e, {"v": 2, "type": "recheck", "more": False, "items": [
        {"id": "cmd_done", "seq": 5, "generation": 1, "boot": e.boot, "tracking": "volatile"},
        {"id": "cmd_never", "seq": 9, "generation": 1, "boot": e.boot, "tracking": "volatile"}]})
    o = rel.take()
    assert o[0]["type"] == "outcome" and o[0]["id"] == "cmd_done" and o[0]["status"] == "done"
    assert o[0]["result"] == {"relay": True}
    assert o[1]["id"] == "cmd_never" and o[1]["status"] == "not_executed"


def test_heartbeat_compact():
    e, r, rel, _ = make()
    advance(120000)
    e._tick()
    assert rel.take() == [{"v": 2, "type": "ping"}]
    rel.send(e, {"v": 2, "type": "pong"})
    advance(149999)
    e._tick()
    assert e.ready
    advance(1)
    e._tick()
    assert e._phase == core._WAITING


def test_text_on_compact_session_ignored():
    e, r, rel, _ = make()
    logs = []
    e.log = logs.append
    e._on_message('{"v":2,"type":"ping"}')  # the other codec: ignored, not executed
    e._on_message(b"\xee\x00\x00")  # not a frame a board takes: ignored
    assert rel.take() == [] and e.ready and len(logs) == 1
    # A wrong length (spec 3.1, conformance C2): error invalid_frame, then the connection closes.
    e._on_message(b"\x21\x00\x0a\x00\x00\x00")
    assert rel.take() == [{"v": 2, "type": "error", "code": "invalid_frame", "message": ""}]
    assert e._phase == core._WAITING


def test_required_field_refused():
    e, r, rel, calls = make()
    r.command("needs", {"type": "object", "required": ["b"]}, "read_only", handler=lambda a: calls.append(a))
    connect(e, rel)
    rel.send(e, cmd("cmd_req", 30, command="needs", args={"i": 5}))
    run(e._service())
    f = rel.take()[0]
    assert f["type"] == "error" and f["code"] == "invalid_args" and calls == []


def test_oversized_result_truncated():
    e, r, rel, calls = make()
    r.command("big", None, "read_only", handler=lambda a: {"data": "x" * 70000})
    connect(e, rel)
    rel.send(e, cmd("cmd_big", 31, command="big", args={}))
    run(e._service())
    a = rel.take()[0]
    assert a["type"] == "ack" and a["status"] == "done" and a["result_truncated"] is True and "result" not in a


def test_profile_refusal_waits():
    e, r, rel, _ = make(profile=True, ready=False)
    e._begin()
    e._start_attempt()
    e._on_open(rel)
    rel.take()
    seen = []
    e.on_status = lambda st, d: seen.append((st, d))
    rel.send(e, {"v": 2, "type": "error", "code": "profile_mismatch", "message": "hash"})
    assert e._phase == core._WAITING and 150000 <= e.retry_delay_ms <= 300000
    assert (core.INVALID_CAPABILITIES, "profile_mismatch") in seen and e.last_error == "profile_mismatch"


def test_profile_typed_values_and_checks():
    e, r, rel, calls = make(profile=True)
    # Fixed encoding: the command is 25 bytes, the handler gets names.
    raw = rel.s.encode(cmd("cmd_9fK2mQ7xR4tY8wZ1aB3c", 1287))[0]
    assert len(raw) == 25
    e._on_message(bytes(raw))
    run(e._service())
    a = rel.take()[0]
    assert calls == [{"on": True}] and a["result"] == {"relay": True} and a["status"] == "done"
    # A result that does not fit the profile's types: failed, invalid_result.
    rel.send(e, cmd("cmd_bad", 1288, args={"on": False}))
    e._queue[-1][0]["args"]["bad"] = 1  # the handler returns {"relay": 3}
    run(e._service())
    a = rel.take()[0]
    assert a["status"] == "failed" and a["error"] == "invalid_result" and "result" not in a
    # Args that do not decode (not a boolean): invalid_args, the handler does not run.
    del calls[:]
    body = bytearray(rel.s.encode(cmd("cmd_x", 1289))[0])
    body[-1] = 9
    e._on_message(bytes(body))
    run(e._service())
    a = rel.take()[0]
    assert a["type"] == "error" and a["code"] == "invalid_args" and calls == []  # refused: not executed
    # Payloads and states are checked against the table when kept.
    assert r.emit_nowait("button_pressed", {"count": 70000}) == core.NOT_ACCEPTED and e.last_error == "invalid_payload"
    assert r.emit_nowait("button_pressed", {"count": 7}) == core.BUFFERED_VOLATILE
    ev = rel.take()[0]
    assert ev["payload"] == {"count": 7}
    assert not r.report({"relay": 1}) and e.last_error == "invalid_state"
    assert r.report({"relay": True})


def test_profile_validation():
    e = Core("k", profile=PROFILE)
    e.device("relay1").command("set_relay", None, "undoable", handler=lambda a: {})
    assert "wire table" in e.validate()
    e = Core("k", profile=PROFILE, table=PROFILE_TABLE)
    e.device("relay1").command("unlock", None, "final", handler=lambda a: {})
    assert "not in the profile" in e.validate()
    e = Core("k", profile=PROFILE, table=PROFILE_TABLE)
    e.device("pump").event("x")
    assert "not in the profile" in e.validate()
    e = Core("k", profile=(1042, 4, "924d33601fda955e"), table=PROFILE_TABLE)
    assert "another profile version" in e.validate()
    e = Core("k", profile=(1042, 3, "abc"), table=PROFILE_TABLE)
    assert "profile must be" in e.validate()
    # JSON codec with a profile: hello.profile with the hash as hex, frames keep names.
    e = Core("k", codec="json", profile=PROFILE, table=PROFILE_TABLE)
    e.device("relay1").command("set_relay", None, "undoable", handler=lambda a: {})
    assert e.validate() == ""
    e._begin()
    e._start_attempt()
    out = []
    e._on_open(lambda t: out.append(json.loads(t)) or True)
    assert out[0]["profile"] == {"number": 1042, "version": 3, "hash": "924d33601fda955e"}
    assert "capabilities" not in out[0]
    try:
        Core("k", codec="xml")
        assert False
    except ValueError:
        pass


def test_journal_by_command_key_across_restart():
    import os
    from agentruntime_edge.store import FileStore

    try:
        os.mkdir("build")
    except OSError:
        pass
    d = "build/compact-journal"
    FileStore(d).open()
    FileStore(d).wipe()

    def board():
        e = Core("are_ep_test", store=d)
        r = e.device("relay1")
        runs = []

        @r.command("dispense", None, "final")
        def dispense(args):
            runs.append(args)
            return {"n": len(runs)}

        return e, runs

    e, runs = board()
    rel = Relay()
    e._begin()
    e._start_attempt()
    e._on_open(rel)
    h = rel.take()[0]
    assert h["device"]["features"] == ["journal", "outbox"] and h["device"]["journal"]["slots"] == 16
    rel.s.set_table(cc.dynamic_table([("relay1", ["dispense"], [])]))
    rel.send(e, {"v": 2, "type": "welcome", "epoch": 1, "generation": 1, "heartbeat_s": 120,
                 "accepted": {"relay1": ["dispense"]}, "pending": {}, "limits": {}})
    rel.send(e, cmd("cmd_dispense_00000000001", 7, command="dispense", args={}, epoch=1, journal=True))
    run(e._service())
    f = rel.take()
    assert [x["type"] for x in f] == ["stage", "stage", "ack"], f
    assert f[2]["id"] == "cmd_dispense_00000000001" and f[2].get("recorded") is not False and f[2]["result"] == {"n": 1}
    # The journal keeps the command key, so a restarted board answers the recheck and refuses to run it again.
    e._phase = core._IDLE
    e2, runs2 = board()
    rel2 = Relay()
    e2._begin()
    e2._start_attempt()
    e2._on_open(rel2)
    rel2.take()
    rel2.s.set_table(cc.dynamic_table([("relay1", ["dispense"], [])]))
    rel2.send(e2, {"v": 2, "type": "welcome", "epoch": 2, "generation": 1, "heartbeat_s": 120,
                   "accepted": {"relay1": ["dispense"]}, "pending": {}, "limits": {},
                   "recheck": [{"id": "cmd_dispense_00000000001", "seq": 7, "generation": 1, "boot": 1,
                                "tracking": "journal"}]})
    o = rel2.take()[0]
    assert o["type"] == "outcome" and o["id"] == "cmd_dispense_00000000001" and o["status"] == "done"
    assert o["result"] == {"n": 1} and o["seq"] == 7
    rel2.send(e2, cmd("cmd_dispense_00000000001", 9, command="dispense", args={}, epoch=2, journal=True))
    run(e2._service())
    a = rel2.take()[0]
    assert a["replayed"] is True and a["result"] == {"n": 1} and runs2 == []


def test_lazy_imports():
    # A board with no persistent store and the compact codec never loads the journal, the file store, the
    # persistent outbox or the JSON codec.
    for m in ("journal", "store", "outbox_store", "codec_json"):
        sys.modules.pop("agentruntime_edge." + m, None)
    e, r, rel, _ = make()
    r.emit_nowait("button_pressed", {"count": 1})
    run(e._service())
    for m in ("journal", "store", "outbox_store", "codec_json"):
        assert "agentruntime_edge." + m not in sys.modules, m


def main():
    names = sorted(k for k in globals() if k.startswith("test_"))
    failed = 0
    for name in names:
        clock[0] = 100000
        try:
            globals()[name]()
            print("ok   ", name)
        except Exception as e:
            failed += 1
            print("FAIL ", name, repr(e))
            try:
                sys.print_exception(e)
            except AttributeError:
                import traceback

                traceback.print_exc()
    print("%d tests, %d failed (%s)" % (len(names), failed, sys.implementation.name))
    sys.exit(1 if failed else 0)


main()
