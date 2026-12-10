# Unit tests for the protocol core and the WebSocket framing, with a fake clock and a fake connection.
# Run from the repository root on both interpreters:
#   python tests/test_core.py
#   micropython tests/test_core.py
import sys

sys.path.insert(0, ".")

import asyncio
import json

from agentruntime_edge import core, ws
from agentruntime_edge.core import Core

clock = [100000]
core.ticks_ms = lambda: clock[0]


def advance(ms):
    clock[0] += ms


def run(coro):
    return asyncio.run(coro)


class Box:
    def __init__(self):
        self.frames = []

    def __call__(self, text):
        self.frames.append(json.loads(text))
        return True

    def take(self):
        f = self.frames
        self.frames = []
        return f


RELAY_SCHEMA = {"type": "object", "properties": {"on": {"type": "boolean"}}, "required": ["on"]}


def make(ready=True, runs=None):
    e = Core("are_ep_test")
    r = e.device("relay1", "Living room switch")
    calls = runs if runs is not None else []

    @r.command("set_relay", RELAY_SCHEMA, "undoable")
    def set_relay(args):
        calls.append(args)
        if args.get("fail"):
            raise ValueError("relay stuck")
        return {"relay": args["on"]}

    r.event("button_pressed")
    r.state({"type": "object", "properties": {"relay": {"type": "boolean"}}})
    box = Box()
    if ready:
        e._begin()
        assert e._start_attempt()
        e._on_open(box)
        hello = box.take()
        assert hello[0]["type"] == "hello"
        e._on_text('{"v":1,"type":"welcome","endpoint_id":"ep_1","accepted":{"relay1":["set_relay"]},"pending":{}}')
        assert e.ready
    return e, r, box, calls


def cmd(cid, args=None, ttl=10000, resource="relay1", command="set_relay"):
    d = {"v": 1, "type": "command", "id": cid, "resource": resource, "command": command, "args": args}
    if ttl is not None:
        d["ttl_ms"] = ttl
    return json.dumps(d)


# ---------------------------------------------------------------------------------------------------------------


def test_backoff_ranges():
    caps = [2000, 4000, 8000, 16000, 32000, 60000, 60000]
    for n, cap in enumerate(caps):
        lo = max(cap // 2, 1000)
        assert core.backoff_delay_ms(n, 0) == lo, (n, core.backoff_delay_ms(n, 0))
        assert core.backoff_delay_ms(n, cap - lo) == cap
        for r in (1, 12345, 4294967295):
            d = core.backoff_delay_ms(n, r)
            assert lo <= d <= cap


def test_valid_name():
    for ok in ("a", "relay1", "set_relay", "a" * 63):
        assert core.valid_name(ok), ok
    for bad in ("", "1a", "A", "_a", "a-b", "a" * 64, "é", None, 3):
        assert not core.valid_name(bad), bad


def test_capability_document_and_hello():
    e, r, box, _ = make(ready=False)
    assert e.validate() == ""
    doc = json.loads(e.capability_document())
    res = doc["resources"][0]
    assert res["key"] == "relay1" and res["resource_type"] == "device" and res["name"] == "Living room switch"
    assert res["commands"]["set_relay"]["class"] == "undoable"
    assert res["commands"]["set_relay"]["input_schema"] == RELAY_SCHEMA
    assert res["events"]["button_pressed"]["payload_schema"] == {"type": "object"}
    assert res["state_schema"]["type"] == "object"
    e._begin()
    e._start_attempt()
    e._on_open(box)
    hello = box.take()[0]
    assert hello["v"] == 1 and hello["fw"].startswith("edge-micropython/") and hello["capabilities"] == doc


def test_validate_rules():
    e = Core("k")
    e.device("Bad")
    assert "key must match" in e.validate()
    e = Core("k")
    r = e.device("ok")
    r.command("x", "not json", "final", handler=lambda a: None)
    assert "not valid JSON" in e.validate()
    e = Core("k")
    e.device("ok").command("x", [1], "final", handler=lambda a: None)
    assert "JSON object" in e.validate()
    e = Core("k")
    e.device("ok").command("x", None, "sometimes", handler=lambda a: None)
    assert "class must be" in e.validate()
    e = Core("k")
    e.device("ok").command("x", {"type": "object", "description": "y" * 17000}, "final", handler=lambda a: None)
    assert "over 16 KB" in e.validate()
    e = Core("k")
    r = e.device("ok")
    r.event("a")
    r.event("a")
    assert "declared twice" in e.validate()
    e = Core("k")
    for i in range(33):
        e.device("r%d" % i)
    assert e.validate() == "at most 32 resources"
    # invalid declarations stop the client before it connects
    e = Core("k")
    e.device("Bad")
    seen = []
    e.on_status = lambda s, d: seen.append(s)
    e._begin()
    assert not e._start_attempt()
    assert e.stopped and seen == [core.INVALID_CAPABILITIES]


def test_ping_pong_echoes_id():
    e, r, box, _ = make()
    e._on_text('{"v":1,"type":"ping","id":"p7"}')
    e._on_text('{"v":1,"type":"ping"}')
    f = box.take()
    assert f == [{"v": 1, "type": "pong", "id": "p7"}, {"v": 1, "type": "pong"}]


def test_ignores_other_versions_unknown_types_and_deep_nesting():
    e, r, box, _ = make()
    e._on_text('{"v":2,"type":"ping"}')
    e._on_text('{"v":1,"type":"something_new"}')
    e._on_text("not json")
    e._on_text('{"v":1,"type":"ping","x":' + "[" * 40 + "]" * 40 + "}")
    assert box.take() == []
    e._on_text('{"v":1,"type":"ping","x":' + "[" * 30 + "]" * 30 + "}")
    assert len(box.take()) == 1


def test_command_ack_dedup_and_expiry():
    e, r, box, calls = make()
    e._on_text(cmd("c1", {"on": True}))
    run(e._service())
    a = box.take()
    assert a == [{"v": 1, "type": "ack", "id": "c1", "status": "done", "result": {"relay": True}}]
    e._on_text(cmd("c1", {"on": True}))  # repeated id: stored answer, not run again
    run(e._service())
    assert box.take() == a and len(calls) == 1
    e._on_text(cmd("c2", {"on": True}, ttl=0))  # ttl_ms 0 is always expired
    run(e._service())
    assert box.take()[0]["error"] == "expired" and len(calls) == 1
    e._on_text(cmd("c3", {"on": False}, ttl=500))  # expires while queued
    advance(500)
    run(e._service())
    assert box.take()[0]["error"] == "expired"
    e._on_text(cmd("c4", {"on": False}, ttl=None))  # no ttl: no deadline
    advance(100000)
    run(e._service())
    assert box.take()[0]["status"] == "done"


def test_command_failures():
    e, r, box, calls = make()
    e._on_text(cmd("c1", {"on": True, "fail": True}))
    e._on_text(cmd("c2", {"on": True}, resource="nope"))
    e._on_text(cmd("c3", {"on": True}, command="nope"))
    e._on_text(cmd("c4", [1, 2]))
    run(e._service())
    f = box.take()
    assert [x["error"] for x in f] == ["relay stuck", "unknown_resource", "unknown_command", "invalid_args"]
    assert all(x["status"] == "failed" for x in f)
    # refusals are remembered too (except unknown_resource, which has no resource to remember them in)
    e._on_text(cmd("c4", {"on": True}))
    run(e._service())
    assert box.take()[0]["error"] == "invalid_args"


def test_busy_when_queue_full():
    e, r, box, _ = make()
    for i in range(17):
        e._on_text(cmd("c%d" % i, {"on": True}))
    assert box.take() == [{"v": 1, "type": "ack", "id": "c16", "status": "failed", "error": "busy"}]
    run(e._service())
    assert len(box.take()) == 16


def test_async_handler():
    e = Core("k")
    r = e.device("relay1")

    @r.command("slow", None, "read_only")
    async def slow(args):
        await asyncio.sleep(0)
        return 42

    e._begin()
    e._start_attempt()
    box = Box()
    e._on_open(box)
    e._on_text('{"v":1,"type":"welcome","accepted":{"relay1":["slow"]}}')
    box.take()
    e._on_text(cmd("c1", {}, command="slow"))
    run(e._service())
    assert box.take()[0]["result"] == {"value": 42}


def test_dedup_window_is_32_per_resource():
    e, r, box, calls = make()
    for i in range(33):
        e._on_text(cmd("c%d" % i, {"on": True}))
        run(e._service())
    box.take()
    e._on_text(cmd("c32", {"on": True}))
    run(e._service())
    assert len(calls) == 33  # remembered
    e._on_text(cmd("c0", {"on": True}))
    run(e._service())
    assert len(calls) == 34  # forgotten: runs again


def test_events_keys_and_rate_limit():
    e, r, box, _ = make()
    sent = sum(1 for _ in range(100) if r.emit_nowait("button_pressed", {"n": 1}))
    assert sent == 50 and e.last_error == "rate_limited"
    keys = [f["key"] for f in box.take()]
    assert len(set(keys)) == 50
    advance(1000)
    sent = sum(1 for _ in range(100) if r.emit_nowait("button_pressed"))
    assert sent == 10
    assert not r.emit_nowait("not_declared") and e.last_error == "unknown_event"
    assert r.emit_nowait("button_pressed", {}, key="mine") is False  # still out of tokens
    advance(100)
    assert r.emit_nowait("button_pressed", {}, key="mine")
    assert box.take()[-1]["key"] == "mine"


def test_event_needs_accepted_resource():
    e, r, box, _ = make()
    e._on_text('{"v":1,"type":"welcome","accepted":{},"pending":{"relay1":["set_relay"]}}')
    assert not r.emit_nowait("button_pressed") and e.last_error == "not_accepted"
    assert e.pending("relay1", "set_relay") and not e.accepted("relay1")


def test_state_at_most_once_a_second_latest_wins():
    e, r, box, _ = make()
    assert r.report({"relay": True})
    assert r.report({"relay": False})
    assert box.take() == [{"v": 1, "type": "state", "resource": "relay1", "state": {"relay": True}}]
    advance(999)
    run(e._service())
    assert box.take() == []
    advance(1)
    run(e._service())
    assert box.take() == [{"v": 1, "type": "state", "resource": "relay1", "state": {"relay": False}}]
    assert not r.report([1]) and e.last_error == "state_not_object"


def test_state_resent_after_reconnect():
    e, r, box, _ = make()
    r.report({"relay": True})
    box.take()
    e._drop()
    advance(5000)
    assert e._start_attempt()
    e._on_open(box)
    box.take()
    advance(5000)
    e._on_text('{"v":1,"type":"welcome","accepted":{"relay1":[]}}')
    run(e._service())
    assert box.take() == [{"v": 1, "type": "state", "resource": "relay1", "state": {"relay": True}}]


def test_desired_applied_then_reported():
    e, r, box, _ = make()
    applied = []

    @r.on_desired
    def apply(desired):
        applied.append(desired)

    r.report({"relay": False, "temp": 20})
    box.take()
    advance(2000)
    e._on_text('{"v":1,"type":"desired","resource":"relay1","state":{"relay":true}}')
    e._on_text('{"v":1,"type":"desired","resource":"nope","state":{"relay":true}}')
    run(e._service())
    assert applied == [{"relay": True}]
    assert box.take() == [{"v": 1, "type": "state", "resource": "relay1", "state": {"relay": True, "temp": 20}}]
    # a handler may report its own reading, or refuse
    r.on_desired(lambda d: {"relay": "stuck"} if False else {"relay": False})
    advance(2000)
    e._on_text('{"v":1,"type":"desired","resource":"relay1","state":{"relay":true}}')
    run(e._service())
    assert box.take()[0]["state"] == {"relay": False}
    r.on_desired(lambda d: False)
    advance(2000)
    e._on_text('{"v":1,"type":"desired","resource":"relay1","state":{"relay":true}}')
    run(e._service())
    assert box.take() == []


def test_recheck_answers_remembered_ids_only():
    e, r, box, calls = make()
    e._on_text(cmd("c1", {"on": True}))
    run(e._service())
    first = box.take()
    e._drop()
    e._start_attempt()
    e._on_open(box)
    box.take()
    e._on_text('{"v":1,"type":"welcome","accepted":{"relay1":["set_relay"]},"recheck":["never_seen","c1"]}')
    assert box.take() == first and len(calls) == 1 and e.rechecks_answered == 1


def test_backoff_and_reset_on_welcome():
    e, r, box, _ = make()
    assert e.failures == 0
    e._drop()
    assert e.failures == 1 and 1000 <= e.retry_delay_ms <= 2000
    for want_lo, want_hi in ((2000, 4000), (4000, 8000)):
        e._start_attempt()
        e._on_disconnect(401)
        assert want_lo <= e.retry_delay_ms <= want_hi and e.last_error == "unauthorized"
    e._start_attempt()
    e._on_disconnect(503)
    assert e.last_error == "unavailable"
    e._start_attempt()
    e._on_open(box)
    e._on_text('{"v":1,"type":"welcome","accepted":{}}')
    assert e.failures == 0


def test_close_reasons():
    e, r, box, _ = make()
    e._on_text('{"v":1,"type":"close","reason":"rotated"}')
    assert 30000 <= e.retry_delay_ms <= 60000 and not e.stopped
    e._start_attempt()
    e._on_open(box)
    e._on_text('{"v":1,"type":"welcome","accepted":{}}')
    e._on_text('{"v":1,"type":"close","reason":"server_shutdown"}')
    assert e.retry_delay_ms <= 2000
    e._start_attempt()
    e._on_open(box)
    e._on_text('{"v":1,"type":"close","reason":"revoked"}')
    assert e.stopped and e.last_error == "revoked"
    e.set_key("are_ep_test")  # the same key does not resume
    assert e.stopped
    e.set_key("are_ep_new")
    assert not e.stopped and e.retry_delay_ms == 0


def test_timers():
    e, r, box, _ = make(ready=False)
    e._begin()
    e._start_attempt()
    e._on_open(box)
    advance(29999)
    e._tick()
    assert e._phase == core._HELLO
    advance(1)
    e._tick()
    assert e._phase == core._WAITING  # no welcome within 30 s
    e._start_attempt()
    e._on_open(box)
    e._on_text('{"v":1,"type":"welcome","accepted":{}}')
    advance(89999)
    e._tick()
    assert e.ready
    e._on_text('{"v":1,"type":"ping"}')
    advance(89999)
    e._tick()
    assert e.ready
    advance(1)
    e._tick()
    assert e._phase == core._WAITING  # no frame for 90 s


class FakeReader:
    def __init__(self, data):
        self.data = data

    async def readexactly(self, n):
        if len(self.data) < n:
            raise EOFError
        d, self.data = self.data[:n], self.data[n:]
        return d


class FakeWriter:
    def __init__(self):
        self.out = b""

    def write(self, b):
        self.out += b

    async def drain(self):
        pass

    def close(self):
        pass


def server_frame(op, payload, fin=True):
    n = len(payload)
    b0 = (0x80 if fin else 0) | op
    if n < 126:
        return bytes((b0, n)) + payload
    if n < 65536:
        return bytes((b0, 126)) + n.to_bytes(2, "big") + payload
    return bytes((b0, 127)) + n.to_bytes(8, "big") + payload


def unmask_client(frame):
    n = frame[1] & 0x7F
    i = 2
    if n == 126:
        n = int.from_bytes(frame[2:4], "big")
        i = 4
    assert frame[1] & 0x80  # clients mask
    mask = frame[i : i + 4]
    return frame[0] & 0x0F, bytes(frame[i + 4 + k] ^ mask[k % 4] for k in range(n))


def test_ws_masking_and_lengths():
    for n in (0, 1, 3, 125, 126, 1000, 65535):
        payload = bytes((k * 7) & 0xFF for k in range(n))
        f = ws.encode_frame(ws.OP_TEXT, payload, b"\x01\x80\x00\xff")
        assert unmask_client(f) == (ws.OP_TEXT, payload), n


def test_ws_recv_fragments_control_frames_and_cap():
    data = (
        server_frame(ws.OP_PING, b"hi")
        + server_frame(ws.OP_TEXT, b'{"a":', fin=False)
        + server_frame(ws.OP_PONG, b"")
        + server_frame(ws.OP_CONT, b"1}")
        + server_frame(ws.OP_BINARY, b"\x00\x01")
        + server_frame(ws.OP_TEXT, b"x" * 300)
        + server_frame(ws.OP_TEXT, "é".encode())
        + server_frame(ws.OP_CLOSE, b"\x03\xe8")
    )
    w = FakeWriter()
    s = ws.WebSocket(FakeReader(data), w, max_size=200)
    assert run(s.recv()) == '{"a":1}'
    assert unmask_client(w.out) == (ws.OP_PONG, b"hi")
    assert run(s.recv()) is None  # binary
    assert run(s.recv()) is None and s.dropped == 1  # over the cap: skipped, connection kept
    assert run(s.recv()) == "é"
    try:
        run(s.recv())
        assert False
    except ws.ClosedError:
        pass
    try:
        run(ws.WebSocket(FakeReader(b"\x81"), FakeWriter()).recv())
        assert False
    except ws.ClosedError:
        pass


def test_ws_accept_key():
    # RFC 6455 section 1.3 example
    want = ws.accept_key(b"dGhlIHNhbXBsZSBub25jZQ==")
    assert want in (None, b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")


def test_tls_roots():
    from agentruntime_edge import tls

    ders = tls.der_list()
    assert len(ders) == 2 and all(d[:1] == b"\x30" for d in ders)  # DER: an ASN.1 SEQUENCE each
    bundle = "".join(tls.pem(b) for b in tls.ROOTS)
    assert tls.der_list(bundle) == ders
    assert tls.der_list(bundle.encode()) == ders
    assert tls.der_list([ders[1]]) == [ders[1]]
    ctx = tls.context()  # both roots load (MicroPython: one DER per load_verify_locations call)
    assert ctx is not None
    try:
        tls.der_list("no certificate here")
        assert False
    except ValueError:
        pass


# ---------------------------------------------------------------------------------------------------------------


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
