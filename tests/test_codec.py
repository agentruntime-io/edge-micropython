# Unit tests for the compact codec (agentruntime_edge/codec_compact.py): the golden vectors shared with
# agentruntime-mcp-go relay/edgecodec (tests/vectors/compact_frames.json), the code tables, the CBOR subset, typed and
# fixed values, and round trips of every frame type in both directions.
# Run from the repository root on both interpreters:
#   python tests/test_codec.py
#   micropython tests/test_codec.py
import sys

sys.path.insert(0, ".")
sys.path.insert(0, "tests")

import json
from binascii import hexlify, unhexlify

import relaycodec as cc
from agentruntime_edge import codec_typed as ct
from agentruntime_edge import codec_compact as dc
from relaycodec import Session, FrameError

with open("tests/vectors/compact_frames.json") as _f:
    VEC = json.load(_f)
PROFILE = VEC["tables"]["profile"]
CAPS = VEC["tables"]["dynamic_capabilities"]
CMD_ID = "cmd_9fK2mQ7xR4tY8wZ1aB3c"


def hx(b):
    return hexlify(bytes(b)).decode()


def dynamic():
    # Numbered from the document's order (CPython and the vectors file keep it; one command, one event here).
    rs = []
    for r in CAPS["resources"]:
        rs.append((r["key"], list(r.get("commands") or {}), list(r.get("events") or {})))
    return cc.dynamic_table(rs)


def pair(kind="profile"):
    """A device session and a relay session sharing a table, as the vectors file describes: generation 1, boot 1,
    seq 1287 names CMD_ID (resource 0, command 1)."""
    t = PROFILE if kind == "profile" else dynamic()
    dev, rel = Session(t), Session(t)
    for s in (dev, rel):
        s.gen = 1
        s.boot = 1
        s.remember(1287, CMD_ID, 0, 1)
    return dev, rel


def same(got, want, skip=()):
    for k in want:
        if k in skip:
            continue
        assert k in got, (k, got)
        assert got[k] == want[k], (k, got[k], want[k])


# ---------------------------------------------------------------------------------------------------------------


def test_vectors_encode_exactly():
    for v in VEC["frames"]:
        dev, rel = pair(v["table"])
        frm = dev if v["dir"] == "up" else rel
        frames = frm.encode(v["json"])
        assert len(frames) == 1, v["name"]
        assert hx(frames[0]) == v["hex"], (v["name"], hx(frames[0]), v["hex"])


def test_vectors_decode_back():
    for v in VEC["frames"]:
        dev, rel = pair(v["table"])
        to = rel if v["dir"] == "up" else dev
        got = to.decode(unhexlify(v["hex"]))
        skip = ("endpoint_id", "id") if v["dir"] == "down" else ()
        same(got, v["json"], skip)


class _Named:
    def __init__(self, name):
        self.name = name


class _Res:
    # What the device codec reads from the core's declarations: key, _commands and _events (names, ids from 1).
    def __init__(self, key, cmds, evs):
        self.key = key
        self._commands = [_Named(n) for n in cmds]
        self._events = [_Named(n) for n in evs]


class _Core:
    # What the device codec reads from the core: the session's generation and boot, and the numbering.
    def __init__(self, kind):
        self._gen = 1
        self._boot = 1
        if kind == "profile":
            self._ptable = ct.profile_table(PROFILE)
        self._resources = [_Res(x["key"], list(x.get("commands") or {}), list(x.get("events") or {}))
                           for x in CAPS["resources"]]


class _Dev:
    # The library's own (device-side) codec bound to a session like the vectors': generation 1, boot 1.
    def __init__(self, kind):
        self.c = dc.Compact()
        self.k = _Core(kind)

    def encode(self, m):
        return self.c.encode(m, self.k)

    def decode(self, f, log):
        return self.c.decode(f, log, self.k)


def device(kind):
    return _Dev(kind)


def as_core(js):
    # The core adds the attempt (seq 1287 names CMD_ID, resource 0, command 1) to frames about a command.
    js = dict(js)
    if js["type"] in ("ack", "stage", "outcome") and js.get("id") == CMD_ID:
        js.update(seq=1287, resource="relay1", command="set_relay")
    return js


def test_device_codec_vectors():
    # The board encodes the frames it sends to exactly the vectors' bytes and decodes the frames it receives.
    up = down = 0
    for v in VEC["frames"]:
        d = device(v["table"])
        if v["dir"] == "up" or v["json"]["type"] == "ping":
            f = d.encode(as_core(v["json"]))
            assert hx(f) == v["hex"], (v["name"], hx(f), v["hex"])
            up += 1
        if v["dir"] == "down":
            got = d.decode(unhexlify(v["hex"]), print)
            same(got, v["json"], ("endpoint_id", "id"))
            if v["json"]["type"] == "command":
                assert got["id"] == hx(cc.command_key(v["json"]["id"])), got["id"]
            down += 1
    assert up == 8 and down == 7, (up, down)


def test_device_codec_bad_frames():
    d = device("profile")
    logs = []
    assert d.decode(b"\x21\x00\x0a\x00\x00\x00", logs.append) is False  # length says 10, 3 follow
    assert d.decode(b"\x21\xff\xff\x00\x00\x00\x03\x00\x00\x00", logs.append) is False  # extended, not MCP
    assert d.decode(b"\x10\x00\x01\x00", logs.append) is None and len(logs) == 1  # short body: skipped
    assert d.decode(b"\xee\x00\x00", logs.append)["type"] == "0xee"  # not a board's frame: the core ignores it
    for bad in ({"v": 2, "type": "ack", "id": "never_seen", "status": "done"},
                {"v": 2, "type": "event", "id": "1.1.1", "resource": "relay1", "event": "nope"},
                {"v": 2, "type": "welcome"}):
        try:
            d.encode(bad)
            assert False, bad
        except dc.FrameError:
            pass


def test_device_cbor_matches_relay():
    for v in (0, 23, 24, 255, 256, 65536, 1 << 32, -1, -500, 0.5, 1.1, True, None, "on", b"\x01",
              {"b": 1, "a": [1, {"z": None}]}, [1.5, -2.25, "x" * 300]):
        x, y = bytearray(), bytearray()
        dc.write(x, v)
        cc.write_generic(y, v)
        assert x == y, v
        assert dc.read(x) == cc.decode_cbor(x)
    assert dc.read(unhexlify("f93e00")) == 1.5 and dc.read(unhexlify("f90001")) == 2.0 ** -24
    for bad in ("5f", "9f", "c100", "f7", "f820", "a20101" + "0102", "820102" + "03", "1901", "3b8000000000000000"):
        try:
            dc.read(unhexlify(bad))
            assert False, bad
        except dc.FrameError:
            pass


def test_device_sees_command_keys():
    dev, rel = Session(PROFILE), Session(PROFILE)
    f = rel.encode({"v": 2, "type": "command", "id": CMD_ID, "seq": 1287, "epoch": 41, "resource": "relay1",
                    "command": "set_relay", "args": {"on": True}, "ttl_ms": 10000})[0]
    d = dev.decode(f)
    ck = hx(cc.command_key(CMD_ID))
    assert d["id"] == ck and len(ck) == 16 and d["args"] == {"on": True} and d["seq"] == 1287
    assert ck == "ab83058de902f438"  # in the vector's bytes
    # The device answers by its key; the relay reads the full id back from the seq.
    a = dev.encode({"v": 2, "type": "ack", "id": ck, "status": "done", "result": {"relay": True}})[0]
    got = rel.decode(a)
    assert got["id"] == CMD_ID and got["seq"] == 1287 and got["result"] == {"relay": True}


def test_code_tables_match_vectors():
    c = VEC["codes"]
    assert c["codec_version"] == cc.CODEC_VERSION
    for name, op in c["opcodes"].items():
        assert cc.OPCODES[name] == int(op, 16), name
    assert len(cc.OPCODES) == len(c["opcodes"])
    for k, n in c["errors"].items():
        assert cc.ERRORS[int(k)] == n and cc.error_code(n) == int(k)
    assert len(cc.ERRORS) - 1 == len(c["errors"])
    for table, key in ((cc.CLOSE_REASONS, "close_reasons"), (cc.STAGES, "stages"),
                       (cc.OUTCOME_STATUS, "outcome_status"), (cc.TRACKING, "tracking"),
                       (cc.DROP_REASONS, "drop_reasons"), (cc.UNAVAILABLE, "unavailable")):
        for k, n in c[key].items():
            assert table[int(k)] == n, (key, k)
        assert len([x for x in table if x]) == len(c[key]), key
    assert list(cc.DEGRADED_BITS) == c["degraded_bits"]
    # The library's own tables are the same.
    assert dc.ERRORS == cc.ERRORS
    assert dc.CODES == (cc.CLOSE_REASONS, cc.STAGES, cc.OUTCOME_STATUS, cc.TRACKING, cc.DROP_REASONS, cc.UNAVAILABLE,
                        cc.DEGRADED_BITS)
    assert cc.error_code("invalid_json") == 1 and cc.error_code("unsupported_frame") == 34
    assert cc.error_code("no_such_code") == 31 and cc.error_name(0) == "failed" and cc.error_name(200) == "failed"


def test_header_and_split():
    assert cc.split(b"\x03\x00\x00")[0] == cc.OPCODES["ping"]
    for bad in (b"\x03\x00", b"\x03\x00\x01", b"\x03\x00\x00\x00", b"\x10\xff\xff\x00\x00\x00\x00"):
        try:
            cc.split(bad)
            assert False, bad
        except FrameError:
            pass
    # The extended length is for MCP frames only.
    big = {"v": 2, "type": "mcp_request", "body": {"x": "y" * 70000}}
    s = Session()
    f = s.encode(big)[0]
    assert f[0] == cc.OPCODES["mcp_request"] and f[1:3] == b"\xff\xff"
    assert s.decode(f)["body"] == big["body"]
    try:
        s.encode({"v": 2, "type": "rekey_ack", "x": "y" * 70000})
        assert False
    except FrameError:
        pass


def test_cbor_subset():
    def enc(v):
        b = bytearray()
        cc.write_generic(b, v)
        return hx(b)

    assert enc(0) == "00" and enc(23) == "17" and enc(24) == "1818" and enc(255) == "18ff"
    assert enc(256) == "190100" and enc(65536) == "1a00010000" and enc(1 << 32) == "1b0000000100000000"
    assert enc(-1) == "20" and enc(-500) == "3901f3"
    assert enc(0.5) == "fa3f000000" and enc(1.1) == "fb3ff199999999999a"  # shortest exact of single or double
    assert enc(True) == "f5" and enc(None) == "f6" and enc("on") == "626f6e" and enc(b"\x01") == "4101"
    assert enc({"b": 1, "a": [1]}) == "a2616181016162" + "01"  # text keys sorted
    # Decoding: half, single and double floats; bool, null.
    assert cc.decode_cbor(unhexlify("f93e00")) == 1.5 and cc.decode_cbor(unhexlify("f90001")) == 2.0 ** -24
    assert cc.decode_cbor(unhexlify("fa3f000000")) == 0.5 and cc.decode_cbor(unhexlify("f6")) is None
    for bad in ("5f", "9f", "c100", "f7", "f820", "a20101" + "0102", "820102" + "03", "1901", "3b8000000000000000"):
        try:
            cc.decode_cbor(unhexlify(bad))
            assert False, bad
        except FrameError:
            pass
    deep = unhexlify("81" * 17 + "00")
    try:
        cc.decode_cbor(deep)
        assert False
    except FrameError:
        pass
    assert cc.decode_cbor(unhexlify("81" * 16 + "00")) is not None


def test_typed_values_every_type():
    fields = [
        {"n": 1, "name": "b", "type": "bool", "required": True},
        {"n": 2, "name": "i8", "type": "int8"}, {"n": 3, "name": "u16", "type": "uint16"},
        {"n": 4, "name": "i32", "type": "int32"}, {"n": 5, "name": "u64", "type": "uint64"},
        {"n": 6, "name": "f32", "type": "float32"}, {"n": 7, "name": "f64", "type": "float64"},
        {"n": 8, "name": "e", "type": "enum", "values": ["off", "auto", "on"]},
        {"n": 9, "name": "s", "type": "string", "max_len": 8}, {"n": 10, "name": "by", "type": "bytes", "max_len": 4},
    ]
    obj = {"b": True, "i8": -5, "u16": 65535, "i32": -70000, "u64": 2 ** 64 - 1, "f32": 0.25, "f64": 0.1,
           "e": "on", "s": "porch", "by": "AAEC"}
    sorted_fields = ct.sorted_fields(fields)
    for enc in ("fixed", "cbor"):
        spec = (True, enc, sorted_fields, False)
        b = bytearray()
        cc.encode_value(b, spec, obj)
        got = cc.decode_value(spec, b)
        assert got == obj, (enc, got)
        b = bytearray()
        cc.encode_value(b, spec, {"b": False})
        assert cc.decode_value(spec, b) == {"b": False}
        # (An empty object in cbor mode is no bytes, as in Go: the required check applies to non-empty maps.)
        for bad in ({} if enc == "fixed" else {"i8": 1}, {"b": 1}, {"b": True, "i8": 128}, {"b": True, "u16": -1},
                    {"b": True, "e": "x"}, {"b": True, "s": "toolongvalue"}, {"b": True, "zz": 1}):
            try:
                cc.encode_value(bytearray(), spec, bad)
                assert False, (enc, bad)
            except FrameError:
                pass
    # float32 in the fixed encoding reads back as the shortest decimal (Go: FormatFloat(x, 'g', -1, 32)); in a CBOR
    # map it is a single-precision float read as a double, as in Go.
    spec = (True, "fixed", sorted_fields, False)
    b = bytearray()
    cc.encode_value(b, spec, {"b": True, "f32": 0.1})
    assert cc.decode_value(spec, b)["f32"] == 0.1
    # Fixed: 9 optional fields -> a 2-byte presence bitmap; the first optional field is the lowest bit.
    b = bytearray()
    cc.encode_value(b, (True, "fixed", sorted_fields, False), {"b": True, "i8": 1})
    assert hx(b) == "0100" + "01" + "01"
    try:
        cc.decode_value((True, "fixed", sorted_fields, False), b + b"\x00")
        assert False
    except FrameError:
        pass
    # Arrays, nested objects and any (cbor only); results may mix field numbers and names.
    nested = ct.sorted_fields([{"n": 2, "name": "pt", "type": "object", "fields": [
        {"n": 1, "name": "x", "type": "int"}]}, {"n": 1, "name": "xs", "type": "array", "items": {"type": "uint8"}},
        {"n": 3, "name": "raw", "type": "any"}])
    spec = (True, "cbor", nested, True)
    v = {"pt": {"x": -3}, "xs": [1, 2], "raw": {"k": [None, "t"]}, "extra": 1.5}
    b = bytearray()
    cc.encode_value(b, spec, v)
    assert cc.decode_value(spec, b) == v
    try:
        cc.encode_value(bytearray(), (True, "cbor", nested, False), v)
        assert False
    except FrameError:
        pass


def test_round_trip_profile_all_frames():
    dev, rel = Session(PROFILE), Session(PROFILE)

    def up(m):
        return rel.decode(dev.encode(m)[0])

    def down(m):
        out = None
        for f in rel.encode(m):
            out = dev.decode(f)
        return out

    hello = {"v": 2, "type": "hello", "fw": "fw-1", "heartbeat_s": 60, "max_rx": 4096,
             "profile": {"number": 1042, "version": 3, "hash": "924d33601fda955e"},
             "device": {"lib": "edge-micropython/0.3.0", "features": ["journal", "outbox", "x_feature"], "boot": 7,
                        "generation": 2, "journal": {"id": "0a1b2c3d", "slots": 8}, "outbox": {"ram": 16,
                        "persistent": 16}, "hardware_id": "hw1",
                        "storage": {"persistent": True, "journal": {"slots": 8, "free": 6, "blocked": 1,
                                    "evicted_unretired": 0}, "outbox": {"ram": [1, 16], "persistent": [2, 16]},
                                    "budget": {"left": 40, "per_hour": 1200}, "oldest_undelivered_s": 5,
                                    "dropped_total": 3, "fallbacks_total": 0, "write_failures": 1,
                                    "degraded": ["journal_full"]}}}
    got = up(hello)
    same(got, hello, ("device",))
    hello["device"]["features"].sort()
    assert got["device"] == hello["device"], got["device"]
    assert dev.boot == 7 and rel.boot == 7

    welcome = {"v": 2, "type": "welcome", "epoch": 41, "generation": 2, "heartbeat_s": 120, "queued": 3,
               "accepted": {"relay1": ["configure", "set_relay"]}, "pending": {},
               "unavailable": {"relay1": {"configure": "journal_required"}},
               "limits": {"mcp_frame_bytes": 65536, "events_per_s": 10, "event_burst": 50, "replay_per_s": 20,
                          "replay_burst": 50, "event_window": 8},
               "recheck": [{"id": "cmd_old0000000000000000", "seq": 99, "generation": 2, "boot": 6,
                            "tracking": "journal"}], "recheck_more": True, "journal_ack": [97, 98]}
    got = down(welcome)
    same(got, welcome, ("endpoint_id", "recheck", "accepted"))
    assert sorted(got["accepted"]["relay1"]) == ["configure", "set_relay"]
    assert got["recheck"][0]["id"] == hx(cc.command_key("cmd_old0000000000000000"))
    assert dev.gen == 2 and rel.gen == 2

    # An outcome for the recheck item: the device names it by its key, the relay reads the full id.
    o = up({"v": 2, "type": "outcome", "id": got["recheck"][0]["id"], "seq": 99, "status": "not_executed"})
    assert o["id"] == "cmd_old0000000000000000" and o["status"] == "not_executed"

    c = down({"v": 2, "type": "command", "id": "cmd_x", "seq": 5, "epoch": 41, "resource": "relay1",
              "command": "configure", "args": {"mode": "off", "levels": []}, "ttl_ms": 70000, "journal": True})
    assert c["args"] == {"mode": "off", "levels": []} and c["journal"] and c["ttl_ms"] == 65535
    k = c["id"]
    assert up({"v": 2, "type": "stage", "id": k, "stage": "received"})["stage"] == "received"
    a = up({"v": 2, "type": "ack", "id": k, "status": "failed", "error": "jammed", "replayed": True,
            "recorded": False, "result": {"ok": False, "diag": "x"}})
    same(a, {"id": "cmd_x", "status": "failed", "error": "jammed", "replayed": True, "recorded": False,
             "result": {"ok": False, "diag": "x"}})
    o = up({"v": 2, "type": "outcome", "id": k, "seq": 5, "status": "executing", "interrupted": True,
            "resolved": True, "result_truncated": True})
    same(o, {"status": "executing", "interrupted": True, "resolved": True, "result_truncated": True, "seq": 5})
    # A late answer the relay's session does not know: by seq only, the result typed from res/cmd.
    rel2 = Session(PROFILE)
    o = rel2.decode(dev.encode({"v": 2, "type": "outcome", "id": k, "seq": 5, "status": "done",
                                "result": {"ok": True}})[0])
    assert o["id"] == "" and o["seq"] == 5 and o["result"] == {"ok": True}

    # Records: live, replayed from an earlier boot with a key, time unknown, ts; drop reports; state both ways.
    e = up({"v": 2, "type": "event", "id": "2.7.1", "resource": "relay1", "event": "button_pressed",
            "payload": {"count": 3}, "age_ms": 0, "replay": False})
    same(e, {"id": "2.7.1", "age_ms": 0, "payload": {"count": 3}, "replay": False})
    e = up({"v": 2, "type": "event", "id": "1.3.9", "resource": "relay1", "event": "reading",
            "payload": {"celsius": -1.25, "note": "n"}, "ts": 1765700000000, "key": "k", "replay": True})
    same(e, {"id": "1.3.9", "ts": 1765700000000, "key": "k", "replay": True,
             "payload": {"celsius": -1.25, "note": "n"}})
    e = up({"v": 2, "type": "event", "id": "2.7.2", "resource": "relay1", "event": "button_pressed",
            "payload": {}, "replay": True})
    assert "age_ms" not in e and "ts" not in e and e["payload"] == {}
    d = up({"v": 2, "type": "events_dropped", "id": "2.7.3", "resource": "relay1", "event": "button_pressed",
            "reason": "overflow", "count": 4, "ranges": [[1, 2], [5, 6]], "age_ms": 10, "replay": False})
    same(d, {"reason": "overflow", "count": 4, "ranges": [[1, 2], [5, 6]], "age_ms": 10})
    st = up({"v": 2, "type": "state", "resource": "relay1", "history": True, "id": "2.7.4", "state": {"relay": True},
             "age_ms": 5, "replay": False})
    same(st, {"history": True, "id": "2.7.4", "state": {"relay": True}, "age_ms": 5})
    assert down({"v": 2, "type": "desired", "resource": "relay1", "state": {"relay": False}})["state"] == {
        "relay": False}

    # event_ack: ranges, refusals, and one frame per (generation, boot).
    frames = rel.encode({"v": 2, "type": "event_ack", "ids": ["2.7.1", "2.7.2", "2.7.3", "2.7.9", "1.3.9"],
                         "refused": [{"id": "2.7.4", "code": "invalid_payload"}]})
    assert len(frames) == 2
    a1, a2 = dev.decode(frames[0]), dev.decode(frames[1])
    assert a1["ids"] == ["2.7.1", "2.7.2", "2.7.3", "2.7.9"] and a1["refused"] == [
        {"id": "2.7.4", "code": "invalid_payload"}]
    assert a2["ids"] == ["1.3.9"] and len(frames[0]) == 3 + 1 + 1 + 2 * 5 + 1 + 5

    # Errors: about a command (seq), about a record (rid), retry_after and a message; close; journal_ack; recheck.
    err = up({"v": 2, "type": "error", "id": k, "code": "journal_busy", "message": "later"})
    same(err, {"id": "cmd_x", "code": "journal_busy", "message": "later"})
    err = down({"v": 2, "type": "error", "id": "2.7.1", "code": "rate_limited", "retry_after_ms": 2000})
    same(err, {"id": "2.7.1", "code": "rate_limited", "retry_after_ms": 2000, "message": ""})
    assert down({"v": 2, "type": "close", "reason": "revoked"}) == {"v": 2, "type": "close", "reason": "revoked"}
    assert down({"v": 2, "type": "journal_ack", "seqs": [1, 2]})["seqs"] == [1, 2]
    rc = down({"v": 2, "type": "recheck", "more": False, "items": [{"id": "cmd_y", "seq": 8, "generation": 2,
                                                                    "boot": 7, "tracking": "volatile"}]})
    assert rc["items"][0]["tracking"] == "volatile" and rc["more"] is False
    h = up({"v": 2, "type": "health", "storage": hello["device"]["storage"]})
    assert h["storage"] == hello["device"]["storage"]
    assert up({"v": 2, "type": "sleep", "for_s": 600})["for_s"] == 600
    assert up({"v": 2, "type": "pong"}) == {"v": 2, "type": "pong"}
    m = up({"v": 2, "type": "ota_status", "status": "downloading", "progress": 0.5, "sig": "AAEC"})
    assert m == {"v": 2, "type": "ota_status", "status": "downloading", "progress": 0.5, "sig": "AAEC"}


def test_dynamic_text_keys():
    dev, rel = pair("dynamic")
    f = rel.encode({"v": 2, "type": "command", "id": "cmd_d", "seq": 9, "epoch": 1, "resource": "relay1",
                    "command": "set_relay", "args": {"on": True, "nested": {"a": [1, 2.5, None]}}, "ttl_ms": 100})[0]
    d = dev.decode(f)
    assert d["args"] == {"on": True, "nested": {"a": [1, 2.5, None]}}
    a = rel.decode(dev.encode({"v": 2, "type": "ack", "id": d["id"], "status": "done", "result": {"x": "y"}})[0])
    assert a["result"] == {"x": "y"} and a["id"] == "cmd_d"


def test_bad_args_reach_the_device_as_invalid():
    # A typed command whose args do not decode reaches the device with args False: it answers invalid_args.
    dev, rel = Session(PROFILE), Session(PROFILE)
    body = bytearray(rel.encode({"v": 2, "type": "command", "id": "c", "seq": 1, "epoch": 1, "resource": "relay1",
                                 "command": "set_relay", "args": {"on": True}, "ttl_ms": 1})[0])
    body[-1] = 7  # not a boolean
    assert dev.decode(body)["args"] is False


def main():
    names = sorted(k for k in globals() if k.startswith("test_"))
    failed = 0
    for name in names:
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
