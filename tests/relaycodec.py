# The relay's side of the compact codec, for tests and tools: a complete port of agentruntime-mcp-go relay/edgecodec
# (both directions of every frame, map frames, the session). The library's own codec (agentruntime_edge/codec_compact.py)
# has only the device's half; this one plays the relay in the tests and in tests/compact_relay.py, and both are checked
# against the golden vectors. Typed values come from the library (agentruntime_edge/codec_typed.py).
# Runs on CPython and on the MicroPython unix port (needs hashlib.sha256 for command keys).
# SPDX-License-Identifier: MIT
import struct
from binascii import hexlify, b2a_base64, a2b_base64

try:
    from micropython import const
except ImportError:  # CPython

    def const(x):
        return x


CODEC_VERSION = const(1)
MAX_BODY = const(0xFFFE)  # device frames; MCP frames may use the extended length
MAX_DEPTH = const(16)

_OP_HELLO = const(0x01)
_OP_WELCOME = const(0x02)
_OP_PING = const(0x03)
_OP_PONG = const(0x04)
_OP_CLOSE = const(0x05)
_OP_ERROR = const(0x06)
_OP_SLEEP = const(0x07)
_OP_HEALTH = const(0x08)
_OP_COMMAND = const(0x10)
_OP_ACK = const(0x11)
_OP_STAGE = const(0x12)
_OP_OUTCOME = const(0x13)
_OP_RECHECK = const(0x14)
_OP_JOURNAL_ACK = const(0x15)
_OP_EVENT = const(0x20)
_OP_EVENT_ACK = const(0x21)
_OP_EVENTS_DROPPED = const(0x22)
_OP_STATE = const(0x23)
_OP_DESIRED = const(0x24)
_OP_MCP_REQUEST = const(0x40)
_OP_MCP_RESPONSE = const(0x41)

OPCODES = {
    "hello": 0x01, "welcome": 0x02, "ping": 0x03, "pong": 0x04, "close": 0x05, "error": 0x06, "sleep": 0x07,
    "health": 0x08, "auth": 0x09, "command": 0x10, "ack": 0x11, "stage": 0x12, "outcome": 0x13, "recheck": 0x14,
    "journal_ack": 0x15, "event": 0x20, "event_ack": 0x21, "events_dropped": 0x22, "state": 0x23, "desired": 0x24,
    "rekey": 0x30, "rekey_ack": 0x31, "ota": 0x38, "ota_cancel": 0x39, "ota_status": 0x3A, "mcp_request": 0x40,
    "mcp_response": 0x41,
}
OP_NAMES = {}
for _k in OPCODES:
    OP_NAMES[OPCODES[_k]] = _k
MAP_FRAMES = (0x30, 0x31, 0x38, 0x39, 0x3A, 0x40, 0x41)  # a CBOR map with the v2 field names (spec 3.4)

# Code tables (spec 3.3 plus what agentruntime-mcp-go added: 48-50). Index = code; code 0 and unknown codes read as
# "failed".
ERRORS = (
    "", "invalid_frame", "unsupported_version", "frame_too_large", "invalid_capabilities", "unknown_resource",
    "unknown_command", "unknown_event", "invalid_event", "invalid_payload", "invalid_state", "payload_too_large",
    "rate_limited", "slow_down", "unavailable", "not_ready", "duplicate", "stale_session", "expired", "stale_command",
    "superseded", "journal_full", "journal_busy", "storage_failed", "invalid_stage", "invalid_outcome",
    "invalid_event_id", "stale_generation", "invalid_args", "busy", "not_accepted", "failed", "journal_required",
    "unsupported_transport", "unknown_type", "invalid_hello", "invalid_sleep", "invalid_health", "invalid_ack",
    "invalid_order", "invalid_ota_status", "unknown_rekey", "unknown_profile", "profile_mismatch",
    "profile_not_allowed", "incompatible_profile", "auth_required", "heartbeat_out_of_range", "hello_timeout",
    "json_too_deep", "invalid_state_history",
)
CLOSE_REASONS = ("", "revoked", "rotated", "replaced", "server_shutdown", "reconfigured", "rekey", "protocol_error",
                 "heartbeat_timeout")
STAGES = ("", "received", "executing")
OUTCOME_STATUS = ("done", "failed", "executing", "not_executed", "forgotten")
TRACKING = ("volatile", "journal")
DROP_REASONS = ("overflow", "expired", "sleep")
UNAVAILABLE = ("", "journal_required", "incompatible_profile")
DEGRADED_BITS = ("budget_low", "budget_exhausted", "journal_full", "storage_failed", "outbox_full")


def _name(table, code):
    return table[code] if 0 <= code < len(table) else ""


def _code(table, name):
    for i in range(len(table)):
        if table[i] == name and name:
            return i
    return -1


def error_code(name):
    """The numeric code of an error name (31 "failed" for a name without one)."""
    if name == "invalid_json":
        name = "invalid_frame"
    elif name == "unsupported_frame":
        name = "unknown_type"
    c = _code(ERRORS, name)
    return 31 if c < 1 else c


def error_name(code):
    return ERRORS[code] if 0 < code < len(ERRORS) else "failed"


from agentruntime_edge.codec_compact import FrameError  # noqa: E402 - one error class for both codecs


def command_key(cid):
    """The 8-byte key that names a command on the device: the first 8 bytes of SHA-256 of its id (spec 3.2)."""
    from hashlib import sha256

    return sha256(cid.encode()).digest()[:8]


def _hex(b):
    return hexlify(b).decode()


def _b64(b):
    return b2a_base64(b).decode().strip()


def parse_rid(s):
    """(generation, boot, hseq) of a record id "<generation>.<boot>.<hseq>", or None."""
    if not isinstance(s, str):
        return None
    p = s.split(".")
    if len(p) != 3:
        return None
    for x in p:
        if not x or not x.isdigit() or len(x) > 10 or int(x) > 0xFFFFFFFF:
            return None
    return int(p[0]), int(p[1]), int(p[2])


def _rid(g, b, h):
    return "%d.%d.%d" % (g, b, h)


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _has(m, k):
    return m.get(k) is not None


def _clamp(v, hi):
    v = _int(v) or 0
    return 0 if v < 0 else (hi if v > hi else v)


# --- byte writer (a bytearray; frames start with 3 header bytes that _finish fills in) ---------------------------


def _u8(b, v):
    b.append(v & 0xFF)


def _u16(b, v):
    b.append((v >> 8) & 0xFF)
    b.append(v & 0xFF)


def _u32(b, v):
    b.extend(struct.pack(">I", v))


def _str8(b, s):
    e = s.encode() if isinstance(s, str) else bytes(s)
    if len(e) > 255:
        e = e[:255]
    b.append(len(e))
    b.extend(e)


def _start(op):
    b = bytearray(3)
    b[0] = op
    return b


def _finish(b):
    n = len(b) - 3
    if n > MAX_BODY:
        if b[0] != _OP_MCP_REQUEST and b[0] != _OP_MCP_RESPONSE:
            raise FrameError("frame too long")
        return bytes(b[:1]) + b"\xff\xff" + struct.pack(">I", n) + bytes(b[3:])
    b[1] = n >> 8
    b[2] = n & 0xFF
    return b


def split(f):
    """(op, body) of one frame (a WebSocket message or an MQTT payload: exactly one frame). body is a memoryview."""
    if len(f) < 3:
        raise FrameError("bad length")
    mv = memoryview(f)
    op = f[0]
    n = (f[1] << 8) | f[2]
    hl = 3
    if n == 0xFFFF:
        if op != _OP_MCP_REQUEST and op != _OP_MCP_RESPONSE:
            raise FrameError("bad length")
        if len(f) < 7:
            raise FrameError("bad length")
        n = struct.unpack_from(">I", f, 3)[0]
        hl = 7
    if len(f) - hl != n:
        raise FrameError("bad length")
    return op, mv[hl:]


class _Rd:
    """Reads a frame body (big-endian)."""

    def __init__(self, b):
        self.b = b
        self.p = 0

    def need(self, n):
        if self.p + n > len(self.b):
            raise FrameError("bad length")

    def u8(self):
        self.need(1)
        v = self.b[self.p]
        self.p += 1
        return v

    def u16(self):
        self.need(2)
        p = self.p
        self.p = p + 2
        return (self.b[p] << 8) | self.b[p + 1]

    def u32(self):
        self.need(4)
        v = struct.unpack_from(">I", self.b, self.p)[0]
        self.p += 4
        return v

    def u64(self):
        self.need(8)
        v = struct.unpack_from(">Q", self.b, self.p)[0]
        self.p += 8
        return v

    def take(self, n):
        self.need(n)
        p = self.p
        self.p = p + n
        return self.b[p : p + n]

    def str8(self):
        return bytes(self.take(self.u8())).decode()

    def rest(self):
        p = self.p
        self.p = len(self.b)
        return self.b[p:]

    def end(self):
        if self.p != len(self.b):
            raise FrameError("bad length")


# --- CBOR subset (spec 2.3): definite lengths, no tags, false/true/null, half/single/double floats, depth 16 ------


def _head(b, major, n):
    m = major << 5
    if n < 24:
        b.append(m | n)
    elif n < 0x100:
        b.append(m | 24)
        b.append(n)
    elif n < 0x10000:
        b.append(m | 25)
        _u16(b, n)
    elif n < 0x100000000:
        b.append(m | 26)
        _u32(b, n)
    else:
        b.append(m | 27)
        b.extend(struct.pack(">Q", n))


def _cint(b, n):
    if n >= 0:
        if n > 0xFFFFFFFFFFFFFFFF:
            raise FrameError("int range")
        _head(b, 0, n)
    else:
        if n < -0x10000000000000000:
            raise FrameError("int range")
        _head(b, 1, -1 - n)


def _cfloat(b, f):
    # The shortest of single or double precision that holds f exactly (half precision is decoded, not written).
    try:
        s = struct.pack(">f", f)
        if struct.unpack(">f", s)[0] == f or f != f:
            b.append(0xFA)
            b.extend(s)
            return
    except OverflowError:
        pass
    b.append(0xFB)
    b.extend(struct.pack(">d", f))


def _ctext(b, s):
    e = s.encode()
    _head(b, 3, len(e))
    b.extend(e)


def write_generic(b, v, depth=0):
    """A JSON-shaped value (and bytes) as CBOR; text-keyed maps in sorted key order, so the bytes are
    deterministic."""
    if depth > MAX_DEPTH:
        raise FrameError("too deep")
    if v is None:
        b.append(0xF6)
    elif v is True:
        b.append(0xF5)
    elif v is False:
        b.append(0xF4)
    elif isinstance(v, int):
        _cint(b, v)
    elif isinstance(v, float):
        _cfloat(b, v)
    elif isinstance(v, str):
        _ctext(b, v)
    elif isinstance(v, (bytes, bytearray, memoryview)):
        _head(b, 2, len(v))
        b.extend(v)
    elif isinstance(v, (list, tuple)):
        _head(b, 4, len(v))
        for e in v:
            write_generic(b, e, depth + 1)
    elif isinstance(v, dict):
        _head(b, 5, len(v))
        for k in sorted(v):
            if not isinstance(k, str):
                raise FrameError("bad map key")
            _ctext(b, k)
            write_generic(b, v[k], depth + 1)
    else:
        raise FrameError("bad value")


def _write_intmap(b, m):
    # A map with unsigned integer keys in ascending order.
    keys = sorted(m)
    _head(b, 5, len(keys))
    for k in keys:
        _head(b, 0, k)
        write_generic(b, m[k], 0)


def _half(h):
    exp = (h >> 10) & 0x1F
    frac = h & 0x3FF
    sign = -1.0 if h & 0x8000 else 1.0
    if exp == 0:
        return sign * frac * 2.0 ** -24
    if exp == 31:
        return sign * float("inf") if frac == 0 else float("nan")
    return sign * (1 + frac / 1024) * 2.0 ** (exp - 15)


def _cread(r, depth):
    # One item: int, bytes, str, list, dict (int or text keys), bool, None or float.
    if depth > MAX_DEPTH:
        raise FrameError("too deep")
    c = r.u8()
    major = c >> 5
    info = c & 0x1F
    if info < 24:
        arg = info
    elif info == 24:
        arg = r.u8()
    elif info == 25:
        arg = r.u16()
    elif info == 26:
        arg = r.u32()
    elif info == 27:
        arg = r.u64()
    else:
        raise FrameError("bad CBOR")
    if major == 0:
        return arg
    if major == 1:
        if arg > 0x7FFFFFFFFFFFFFFF:
            raise FrameError("bad CBOR")
        return -1 - arg
    if major == 2:
        return bytes(r.take(arg))
    if major == 3:
        return bytes(r.take(arg)).decode()
    if major == 4:
        if arg > len(r.b):
            raise FrameError("bad CBOR")
        out = []
        for _ in range(arg):
            out.append(_cread(r, depth + 1))
        return out
    if major == 5:
        if arg > len(r.b):
            raise FrameError("bad CBOR")
        out = {}
        for _ in range(arg):
            k = _cread(r, depth + 1)
            if isinstance(k, bool) or not isinstance(k, (int, str)) or (isinstance(k, int) and k < 0):
                raise FrameError("bad map key")
            if k in out:
                raise FrameError("bad CBOR")
            out[k] = _cread(r, depth + 1)
        return out
    if major == 6:
        raise FrameError("bad CBOR")
    if info == 20:
        return False
    if info == 21:
        return True
    if info == 22:
        return None
    if info == 25:
        return _half(arg)
    if info == 26:
        return struct.unpack(">f", struct.pack(">I", arg))[0]
    if info == 27:
        return struct.unpack(">d", struct.pack(">Q", arg))[0]
    raise FrameError("bad CBOR")


def decode_cbor(b):
    """Exactly one CBOR item from b."""
    r = _Rd(b)
    v = _cread(r, 0)
    if r.p != len(b):
        raise FrameError("bad CBOR")
    return v


def json_value(v, depth=0):
    """A decoded CBOR value as a JSON value: bytes become base64, maps need text keys."""
    if depth > MAX_DEPTH:
        raise FrameError("too deep")
    if isinstance(v, (bytes, bytearray)):
        return _b64(v)
    if isinstance(v, float):
        if v - v != 0:
            raise FrameError("bad value")
        return v
    if isinstance(v, list):
        return [json_value(e, depth + 1) for e in v]
    if isinstance(v, dict):
        out = {}
        for k in v:
            if not isinstance(k, str):
                raise FrameError("bad map key")
            out[k] = json_value(v[k], depth + 1)
        return out
    return v


# --- values ----------------------------------------------------------------------------------------------------------
# A value spec is a tuple (typed, encoding, fields, mixed): typed False = dynamic mode (CBOR maps with text keys);
# encoding "fixed" or "cbor"; fields sorted by number; mixed = results may carry undeclared text keys (cbor only).
# Typed values (profile mode) are in codec_typed.py, imported on first use.

UNTYPED = (False, "cbor", None, False)
def encode_value(b, spec, obj):
    """Appends a value (a dict; None is {}) to b. An empty map in cbor mode adds nothing."""
    if obj is None:
        obj = {}
    if not isinstance(obj, dict):
        raise FrameError("not a map")
    if spec[0]:
        from agentruntime_edge.codec_typed import encode_typed

        encode_typed(b, spec, obj)
    elif obj:
        write_generic(b, obj, 0)


def decode_value(spec, b):
    """A value's bytes as a dict. No bytes is an empty dict (cbor mode)."""
    if spec[0]:
        from agentruntime_edge.codec_typed import decode_typed

        return decode_typed(spec, b)
    if len(b) == 0:
        return {}
    m = decode_cbor(b)
    if not isinstance(m, dict):
        raise FrameError("not a map")
    return json_value(m, 0)


# --- wire table ------------------------------------------------------------------------------------------------------


class _Res:
    __slots__ = ("index", "key", "cmds", "evs", "state")


class Table:
    """A session's numbering: the wire table control answers on announce (mode "profile", typed fields), or one
    numbered from a capability document (mode "dynamic"). Built from a dict of that shape (the vectors file's
    tables.profile)."""

    def __init__(self, t):
        self.typed = t.get("mode") == "profile"
        if self.typed:
            from agentruntime_edge.codec_typed import sorted_fields as _sorted_fields
        self.profile = t.get("profile")
        self.by_key = {}
        self.by_index = {}
        for r in t.get("resources") or ():
            x = _Res()
            x.index = r["index"]
            x.key = r["key"]
            x.cmds = []  # [id, name, args spec, result spec]
            for c in r.get("commands") or ():
                if self.typed:
                    ae = "fixed" if c.get("args_encoding") == "fixed" else "cbor"
                    re_ = "fixed" if c.get("result_encoding") == "fixed" else "cbor"
                    a = (True, ae, _sorted_fields(c.get("args")), False)
                    rs = (True, re_, _sorted_fields(c.get("result")), re_ == "cbor")
                else:
                    a = rs = UNTYPED
                x.cmds.append((c["id"], c["name"], a, rs))
            x.evs = []  # [id, name, spec]
            for e in r.get("events") or ():
                s = UNTYPED
                if self.typed:
                    s = (True, "fixed" if e.get("encoding") == "fixed" else "cbor", _sorted_fields(e.get("fields")),
                         False)
                x.evs.append((e["id"], e["name"], s))
            x.state = UNTYPED
            if self.typed and r.get("state"):
                x.state = (True, "fixed" if r.get("state_encoding") == "fixed" else "cbor",
                           _sorted_fields(r["state"]), False)
            self.by_key[x.key] = x
            self.by_index[x.index] = x

    @staticmethod
    def find(items, k, i):
        # items: the cmds or evs list; k 0 = by id, 1 = by name.
        for it in items:
            if it[k] == i:
                return it
        return None


def dynamic_table(resources):
    """A dynamic-mode table dict from [(key, [command names], [event names])] in declaration order (spec 2.5)."""
    out = []
    for i in range(len(resources)):
        key, cmds, evs = resources[i]
        out.append({"index": i, "key": key, "commands": [{"id": n + 1, "name": cmds[n]} for n in range(len(cmds))],
                    "events": [{"id": n + 1, "name": evs[n]} for n in range(len(evs))]})
    return {"mode": "dynamic", "resources": out}


# --- session ---------------------------------------------------------------------------------------------------------


class Session:
    """One endpoint's codec state: the table, generation and boot, and seq <-> command id (the last `memory`
    attempts). A device keeps one Session across reconnects (seq is unique per endpoint), so an answer sent after a
    reconnect still finds its seq."""

    def __init__(self, table=None, memory=512):
        self.table = None
        self.gen = 0
        self.boot = 0
        self.memory = memory
        self._order = []
        self._by_seq = {}  # seq -> [id, res, cmd]
        self._by_id = {}  # id -> seq
        if table is not None:
            self.set_table(table)

    def set_table(self, t):
        self.table = t if isinstance(t, Table) or t is None else Table(t)

    def remember(self, seq, cid, res, cmd):
        old = self._by_seq.get(seq)
        if old is not None:
            if res < 0:
                res, cmd = old[1], old[2]
        else:
            self._order.append(seq)
            if len(self._order) > self.memory:
                gone = self._order.pop(0)
                r = self._by_seq.pop(gone, None)
                if r is not None and self._by_id.get(r[0]) == gone:
                    del self._by_id[r[0]]
        self._by_seq[seq] = (cid, res, cmd)
        if cid:
            self._by_id[cid] = seq

    def ref(self, seq):
        return self._by_seq.get(seq)

    def seq_of(self, cid):
        """(seq, (id, res, cmd)) of a command id this session saw, or None."""
        seq = self._by_id.get(cid)
        return None if seq is None else (seq, self._by_seq[seq])

    def _t(self):
        if self.table is None:
            raise FrameError("no numbering")
        return self.table

    def resource(self, key):
        r = self._t().by_key.get(key)
        if r is None:
            raise FrameError("not numbered: %s" % key)
        return r

    def value_spec(self, kind, res, name):
        """The value spec of a command's result ("r"), an event's payload ("e") or a resource's state ("s")."""
        r = self.resource(res)
        if kind == "s":
            return r.state
        it = Table.find(r.cmds if kind == "r" else r.evs, 1, name)
        if it is None:
            raise FrameError("not numbered: %s" % name)
        return it[3] if kind == "r" else it[2]

    # -- encode -----------------------------------------------------------------------------------------------------

    def encode(self, m):
        """One v2 frame (a dict) as compact frames: one, or several for an event_ack whose ids span more than one
        (generation, boot)."""
        t = m.get("type")
        op = OPCODES.get(t)
        if op is None:
            raise FrameError("no opcode: %s" % t)
        b = _start(op)
        if op != _OP_PING and op != _OP_PONG:
            fn = _ENCODERS.get(op)
            if fn is None:  # the relay's side, and map frames (OTA, rekey, MCP)
                return _peer_encode(self, op, m)
            fn(self, b, m)
        return [_finish(b)]

    # -- decode -----------------------------------------------------------------------------------------------------

    def decode(self, f):
        """One compact frame as its v2 frame (a dict)."""
        op, body = split(f)
        typ = OP_NAMES.get(op)
        if typ is None:
            raise FrameError("no opcode: %d" % op)
        o = {"v": 2, "type": typ}
        if op == _OP_PING or op == _OP_PONG:
            if len(body):
                raise FrameError("bad length")
            return o
        fn = _DECODERS.get(op)
        if fn is None:
            return _peer_decode(self, op, body, o)
        r = _Rd(body)
        fn(self, r, o)
        r.end()
        return o


# --- shared frame parts ------------------------------------------------------------------------------------------


def _write_rid(b, rid, s):
    # The record id: hseq, preceded by generation and boot when they are not the session's (returns flag bit0).
    k = parse_rid(rid)
    if k is None:
        raise FrameError("bad record id")
    flag = 0
    if k[0] != s.gen or k[1] != s.boot:
        flag = 1
        _u32(b, k[0])
        _u32(b, k[1])
    _u32(b, k[2])
    return flag


def _read_rid(r, flags, s):
    g, bt = s.gen, s.boot
    if flags & 1:
        g = r.u32()
        bt = r.u32()
    return _rid(g, bt, r.u32())


def _write_time(b, m):
    # bit2 age_ms, bit3 ts, bit4 time unknown; neither = a live record (age 0). Returns the flag bits.
    ts = _int(m.get("ts"))
    if ts is not None:
        b.extend(struct.pack(">Q", ts if ts > 0 else 0))
        return 8
    age = _int(m.get("age_ms"))
    if age is not None:
        if age > 0:
            _u32(b, _clamp(age, 0xFFFFFFFF))
            return 4
        return 0
    return 16


def _read_time(r, flags, o):
    if flags & 8:
        o["ts"] = r.u64()
    elif flags & 4:
        o["age_ms"] = r.u32()
    elif not flags & 16:
        o["age_ms"] = 0


def _storage_values(st):
    # The v2 storage block as the positional array (spec 3.5.1).
    if not isinstance(st, dict):
        raise FrameError("bad storage")
    bits = 0
    for d in st.get("degraded") or ():
        for i in range(len(DEGRADED_BITS)):
            if DEGRADED_BITS[i] == d:
                bits |= 1 << i
    j = st.get("journal") or {}
    bu = st.get("budget") or {}
    ob = st.get("outbox") or {}
    ram = ob.get("ram") or (0, 0)
    pers = ob.get("persistent") or (0, 0)
    vals = (j.get("slots"), j.get("free"), j.get("blocked"), j.get("evicted_unretired"), ram[0], ram[1], pers[0],
            pers[1], bu.get("left"), bu.get("per_hour"), st.get("oldest_undelivered_s"), st.get("dropped_total"),
            st.get("fallbacks_total"), st.get("write_failures"))
    out = [st.get("persistent") is True]
    for v in vals:
        v = _int(v) or 0
        out.append(v if v > 0 else 0)
    out.append(bits)
    return out


def _recheck_items(s, r):
    items = []
    for _ in range(r.u8()):
        seq = r.u32()
        gen = r.u32()
        boot = r.u32()
        k = bytes(r.take(8))
        tr = r.u8()
        hx = _hex(k)
        ref = s.ref(seq)
        cid = hx
        if ref is not None and ref[0] and ref[0] != hx and command_key(ref[0]) == k:
            cid = ref[0]
        else:
            s.remember(seq, hx, -1, -1)
        items.append({"id": cid, "seq": seq, "generation": gen, "boot": boot, "tracking": _name(TRACKING, tr)})
    return items


def _error_text(m):
    e = m.get("error")
    if e is None:
        return ""
    if isinstance(e, str) and e:
        return e
    from json import dumps

    return dumps(e)


def _cmd_spec(s, ref, result):
    t = s.table
    if t is None or ref is None:
        return UNTYPED
    r = t.by_index.get(ref[1])
    c = Table.find(r.cmds, 0, ref[2]) if r is not None else None
    if c is None:
        return UNTYPED
    return c[3] if result else c[2]


# --- device-side encoders ----------------------------------------------------------------------------------------


def _enc_hello(s, b, m):
    dev = m.get("device") or {}
    feats = dev.get("features") or ()
    flags = 0
    if _has(m, "profile"):
        flags |= 1
    if _has(m, "capabilities"):
        flags |= 2
    if "journal" in feats:
        flags |= 4
    if "outbox" in feats:
        flags |= 8
    if "rekey" in feats:
        flags |= 16
    if "ota" in feats:
        flags |= 32
    lim = m.get("limits") or {}
    mcp = _int(lim.get("mcp_frame_bytes"))
    if mcp is not None:
        flags |= 128
    if flags & 3 == 3 or flags & 3 == 0:
        raise FrameError("bad hello")
    boot = _clamp(dev.get("boot"), 0xFFFFFFFF)
    s.boot = boot
    b.append(CODEC_VERSION)
    b.append(flags)
    _u16(b, _clamp(m.get("heartbeat_s"), 0xFFFF))
    _u16(b, _clamp(m.get("max_rx"), 0xFFFF))
    _u32(b, boot)
    _u32(b, _clamp(dev.get("generation"), 0xFFFFFFFF))
    if flags & 1:
        p = m["profile"]
        h = p.get("hash")
        try:
            from binascii import unhexlify

            h = unhexlify(h.encode() if isinstance(h, str) else h)
        except Exception:
            h = b""
        if len(h) != 8:
            raise FrameError("bad hello")
        _u32(b, _clamp(p.get("number"), 0xFFFFFFFF))
        _u16(b, _clamp(p.get("version"), 0xFFFF))
        b.extend(h)
    tail = {}
    if m.get("fw"):
        tail[1] = m["fw"]
    if dev.get("lib"):
        tail[2] = dev["lib"]
    j = dev.get("journal")
    if j is not None:
        try:
            jid = int(j.get("id"), 16)
        except Exception:
            raise FrameError("bad hello")
        tail[3] = [jid, _int(j.get("slots")) or 0]
    o = dev.get("outbox")
    if o is not None:
        tail[4] = [_int(o.get("ram")) or 0, _int(o.get("persistent")) or 0]
    if dev.get("storage") is not None:
        tail[5] = _storage_values(dev["storage"])
    if dev.get("hardware_id"):
        tail[6] = dev["hardware_id"]
    if _has(m, "ota"):
        tail[7] = m["ota"]
    caps = m.get("capabilities")
    if caps is not None:
        if not isinstance(caps, str):
            from json import dumps

            try:
                caps = dumps(caps, separators=(",", ":"))
            except TypeError:
                caps = dumps(caps)
        tail[8] = caps
    if mcp is not None:
        tail[9] = mcp
    extra = [f for f in feats if f not in ("journal", "outbox", "rekey", "ota")]
    if extra:
        tail[10] = extra
    if _has(dev, "ota"):
        tail[11] = dev["ota"]
    other = {}
    for k in dev:
        if k not in ("lib", "features", "boot", "generation", "journal", "outbox", "storage", "hardware_id", "ota"):
            other[k] = dev[k]
    if other:
        tail[12] = other
    _write_intmap(b, tail)


def _answer_flags(m):
    flags = 0
    if m.get("recorded") is False:
        flags |= 8
    if m.get("result_truncated") is True:
        flags |= 16
    return flags


def _enc_ack(s, b, m):
    x = s.seq_of(m.get("id"))
    if x is None:
        raise FrameError("unknown command %s" % m.get("id"))
    seq, ref = x
    flags = _answer_flags(m)
    if m.get("status") == "failed":
        flags |= 1
    if m.get("replayed") is True:
        flags |= 4
    _enc_answer(s, b, m, seq, ref, flags, -1)


def _enc_outcome(s, b, m):
    seq = _int(m.get("seq"))
    ref = (None, 255, 255)
    x = s.seq_of(m.get("id"))
    if x is not None:
        if seq is None:
            seq = x[0]
        if x[1][1] >= 0:
            ref = x[1]
    elif seq is None:
        raise FrameError("unknown command %s" % m.get("id"))
    status = _code(OUTCOME_STATUS, m.get("status"))
    if status < 0:
        raise FrameError("bad status")
    flags = _answer_flags(m)
    if m.get("resolved") is True:
        flags |= 4
    if m.get("interrupted") is True:
        flags |= 128
    _enc_answer(s, b, m, _clamp(seq, 0xFFFFFFFF), ref, flags, status)


def _enc_answer(s, b, m, seq, ref, flags, status):
    err = _error_text(m)
    if err:
        flags |= 32
    v = None
    if m.get("result") is not None:
        v = bytearray()
        encode_value(v, _cmd_spec(s, ref, True), m["result"])
        flags |= 64
    _u32(b, seq)
    _u8(b, _clamp(ref[1], 255))
    _u8(b, _clamp(ref[2], 255))
    if status >= 0:
        _u8(b, status)
    _u8(b, flags)
    if err:
        _str8(b, err)
    if v is not None:
        b.extend(v)


def _enc_stage(s, b, m):
    x = s.seq_of(m.get("id"))
    if x is None:
        raise FrameError("unknown command %s" % m.get("id"))
    c = _code(STAGES, m.get("stage"))
    if c < 1:
        raise FrameError("bad stage")
    _u32(b, x[0])
    _u8(b, c)


def _enc_error(s, b, m):
    _u8(b, error_code(m.get("code")))
    flags = 0
    tail = bytearray()
    cid = m.get("id")
    if cid:
        if parse_rid(cid) is not None:
            flags |= 2
            rid = bytearray()
            tail.append(_write_rid(rid, cid, s))
            tail.extend(rid)
        else:
            x = s.seq_of(cid)
            if x is not None:
                flags |= 1
                _u32(tail, x[0])
    ra = _int(m.get("retry_after_ms"))
    if ra is not None and ra > 0:
        flags |= 4
    msg = m.get("message")
    if isinstance(msg, str) and msg:
        flags |= 8
    _u8(b, flags)
    b.extend(tail)
    if flags & 4:
        _u32(b, _clamp(ra, 0xFFFFFFFF))
    if flags & 8:
        _str8(b, msg)


def _record_head(s, m, kind):
    r = s.resource(m.get("resource"))
    e = Table.find(r.evs, 1, m.get("event"))
    if e is None:
        raise FrameError("not numbered: %s" % m.get("event"))
    mid = bytearray()
    flags = _write_rid(mid, m.get("id"), s)
    if m.get("replay") is True:
        flags |= 2
    tm = bytearray()
    flags |= _write_time(tm, m)
    return r, e, flags, mid, tm


def _enc_event(s, b, m):
    r, e, flags, mid, tm = _record_head(s, m, "e")
    key = m.get("key")
    if key:
        flags |= 32
    v = bytearray()
    encode_value(v, e[2], m.get("payload"))
    if v:
        flags |= 64
    _u8(b, flags)
    b.extend(mid)
    _u8(b, r.index)
    _u8(b, e[0])
    b.extend(tm)
    if key:
        _str8(b, key)
    b.extend(v)


def _enc_dropped(s, b, m):
    r, e, flags, mid, tm = _record_head(s, m, "d")
    reason = _code(DROP_REASONS, m.get("reason"))
    ranges = m.get("ranges")
    if reason < 0 or not isinstance(ranges, list) or len(ranges) > 255:
        raise FrameError("bad drop report")
    _u8(b, flags)
    b.extend(mid)
    _u8(b, r.index)
    _u8(b, e[0])
    b.extend(tm)
    _u8(b, reason)
    _u32(b, _clamp(m.get("count"), 0xFFFFFFFF))
    _u8(b, len(ranges))
    for rg in ranges:
        _u32(b, _clamp(rg[0], 0xFFFFFFFF))
        _u32(b, _clamp(rg[1], 0xFFFFFFFF))


def _enc_state(s, b, m):
    r = s.resource(m.get("resource"))
    flags = 0
    mid = bytearray()
    if m.get("history") is True:
        flags = 64 | _write_rid(mid, m.get("id"), s)
        if m.get("replay") is True:
            flags |= 2
    else:
        _u32(mid, _clamp(m.get("sseq"), 0xFFFFFFFF))
    tm = bytearray()
    flags |= _write_time(tm, m)
    _u8(b, flags)
    _u8(b, r.index)
    b.extend(mid)
    b.extend(tm)
    encode_value(b, r.state, m.get("state"))


def _enc_sleep(s, b, m):
    _u32(b, _clamp(m.get("for_s"), 0xFFFFFFFF))


def _enc_health(s, b, m):
    write_generic(b, _storage_values(m.get("storage")), 0)


# --- device-side decoders ----------------------------------------------------------------------------------------


def _dec_welcome(s, r, o):
    t = s._t()
    epoch = r.u32()
    gen = r.u32()
    hb = r.u16()
    queued = r.u16()
    s.gen = gen
    flags = r.u8()
    lim = {"mcp_frame_bytes": 65536}
    for k in ("events_per_s", "event_burst", "replay_per_s", "replay_burst", "event_window"):
        lim[k] = r.u8()
    acc = {}
    pend = {}
    for i in range(r.u8()):
        rf = r.u8()
        a = r.take(r.u8())
        p = r.take(r.u8())
        res = t.by_index.get(i)
        if res is None:
            continue
        if rf & 1:
            acc[res.key] = _names(res, a)
        if len(p):
            pend[res.key] = _names(res, p)
    unav = {}
    for _ in range(r.u8()):
        ri = r.u8()
        ci = r.u8()
        why = r.u8()
        res = t.by_index.get(ri)
        c = Table.find(res.cmds, 0, ci) if res is not None else None
        if c is not None:
            if res.key not in unav:
                unav[res.key] = {}
            unav[res.key][c[1]] = _name(UNAVAILABLE, why)
    rc = _recheck_items(s, r)
    jack = [r.u32() for _ in range(r.u8())]
    eid = ""
    rest = r.rest()
    if len(rest):
        tail = decode_cbor(rest)
        if isinstance(tail, dict):
            if tail.get(1) is not None:
                lim["mcp_frame_bytes"] = tail[1]
            if isinstance(tail.get(2), str):
                eid = tail[2]
    o["endpoint_id"] = eid
    o["epoch"] = epoch
    o["generation"] = gen
    o["heartbeat_s"] = hb
    o["queued"] = queued
    o["accepted"] = acc
    o["pending"] = pend
    o["limits"] = lim
    if unav:
        o["unavailable"] = unav
    if rc:
        o["recheck"] = rc
        o["recheck_more"] = bool(flags & 1)
    if jack:
        o["journal_ack"] = jack


def _names(res, ids):
    out = []
    for i in ids:
        c = Table.find(res.cmds, 0, i)
        if c is not None:
            out.append(c[1])
    return out


def _dec_command(s, r, o):
    t = s._t()
    seq = r.u32()
    epoch = r.u32()
    k = bytes(r.take(8))
    ttl = r.u16()
    ri = r.u8()
    ci = r.u8()
    flags = r.u8()
    args = r.rest()
    res = t.by_index.get(ri)
    if res is None:
        raise FrameError("not numbered")
    c = Table.find(res.cmds, 0, ci)
    if c is None:
        raise FrameError("not numbered")
    hx = _hex(k)
    cid = hx
    ref = s.ref(seq)
    if ref is not None and ref[0] and ref[0] != hx and command_key(ref[0]) == k:
        cid = ref[0]
    s.remember(seq, cid, ri, ci)
    try:
        a = decode_value(c[2], args)
    except FrameError:
        a = False  # the device answers invalid_args (not executed), as for a JSON command whose args are no object
    o["id"] = cid
    o["seq"] = seq
    o["epoch"] = epoch
    o["resource"] = res.key
    o["command"] = c[1]
    o["args"] = a
    o["ttl_ms"] = ttl
    if flags & 1:
        o["journal"] = True
    if flags & 2:
        o["order"] = "latest"


def _dec_recheck(s, r, o):
    o["more"] = bool(r.u8() & 1)
    o["items"] = _recheck_items(s, r)


def _dec_journal_ack(s, r, o):
    o["seqs"] = [r.u32() for _ in range(r.u8())]


def _dec_event_ack(s, r, o):
    flags = r.u8()
    g, bt = s.gen, s.boot
    if flags & 1:
        g = r.u32()
        bt = r.u32()
    ids = []
    for _ in range(r.u8()):
        first = r.u32()
        for j in range(r.u8()):
            ids.append(_rid(g, bt, (first + j) & 0xFFFFFFFF))
    ref = []
    for _ in range(r.u8()):
        h = r.u32()
        ref.append({"id": _rid(g, bt, h), "code": error_name(r.u8())})
    o["ids"] = ids
    o["refused"] = ref


def _dec_desired(s, r, o):
    res = s._t().by_index.get(r.u8())
    if res is None:
        raise FrameError("not numbered")
    o["resource"] = res.key
    o["state"] = decode_value(res.state, r.rest())


def _dec_close(s, r, o):
    code = r.u8()
    flags = r.u8()
    o["reason"] = _name(CLOSE_REASONS, code)
    if flags & 1:
        o["reconnect_after_ms"] = r.u32()


def _dec_error(s, r, o):
    o["code"] = error_name(r.u8())
    flags = r.u8()
    if flags & 1:
        seq = r.u32()
        ref = s.ref(seq)
        if ref is not None and ref[0]:
            o["id"] = ref[0]
        else:
            o["seq"] = seq
    if flags & 2:
        o["id"] = _read_rid(r, r.u8(), s)
    if flags & 4:
        o["retry_after_ms"] = r.u32()
    o["message"] = r.str8() if flags & 8 else ""


_ENCODERS = {
    _OP_HELLO: _enc_hello, _OP_ACK: _enc_ack, _OP_OUTCOME: _enc_outcome, _OP_STAGE: _enc_stage, _OP_ERROR: _enc_error,
    _OP_EVENT: _enc_event, _OP_EVENTS_DROPPED: _enc_dropped, _OP_STATE: _enc_state, _OP_SLEEP: _enc_sleep,
    _OP_HEALTH: _enc_health,
}
_DECODERS = {
    _OP_WELCOME: _dec_welcome, _OP_COMMAND: _dec_command, _OP_RECHECK: _dec_recheck, _OP_JOURNAL_ACK: _dec_journal_ack,
    _OP_EVENT_ACK: _dec_event_ack, _OP_DESIRED: _dec_desired, _OP_CLOSE: _dec_close, _OP_ERROR: _dec_error,
}


# --- the relay's directions and map frames ---

_OP_AUTH = const(0x09)


def _peer_encode(s, op, m):
    if op == _OP_EVENT_ACK:
        return _enc_event_ack(s, m)
    b = _start(op)
    if op in MAP_FRAMES:
        _encode_map(b, op, m)
    else:
        fn = _PEER_ENCODERS.get(op)
        if fn is None:
            raise FrameError("no layout for %s" % m.get("type"))
        fn(s, b, m)
    return [_finish(b)]


def _peer_decode(s, op, body, o):
    if op in MAP_FRAMES:
        return _decode_map(op, o["type"], body)
    fn = _PEER_DECODERS.get(op)
    if fn is None:
        raise FrameError("no layout for opcode 0x%02x" % op)
    r = _Rd(body)
    fn(s, r, o)
    r.end()
    return o


# --- map frames (rekey, rekey_ack, ota, ota_cancel, ota_status, mcp_request, mcp_response): one CBOR map with the
# v2 field names; an MCP body (JSON) travels as a byte string ---------------------------------------------------


def _encode_map(b, op, m):
    o = {}
    for k in m:
        if k != "v" and k != "type":
            o[k] = m[k]
    if (op == _OP_MCP_REQUEST or op == _OP_MCP_RESPONSE) and o.get("body") is not None:
        body = o["body"]
        if not isinstance(body, (bytes, bytearray)):
            from json import dumps

            body = (body if isinstance(body, str) else dumps(body)).encode()
        o["body"] = bytes(body)
    write_generic(b, o, 0)


def _decode_map(op, typ, body):
    m = decode_cbor(body)
    if not isinstance(m, dict):
        raise FrameError("bad map frame")
    raw = None
    if (op == _OP_MCP_REQUEST or op == _OP_MCP_RESPONSE) and isinstance(m.get("body"), bytes):
        raw = m.pop("body")
    o = json_value(m, 0)
    if raw is not None:
        from json import loads

        try:
            o["body"] = loads(raw)
        except ValueError:
            raise FrameError("bad map frame")
    o["v"] = 2
    o["type"] = typ
    return o




def storage_object(a):
    """The positional storage array as the v2 storage block."""
    if not isinstance(a, list) or len(a) != 16:
        raise FrameError("the storage array has 16 entries")
    n = a[1:]
    for x in n:
        if _int(x) is None:
            raise FrameError("storage entries are numbers")
    o = {"persistent": a[0] is True, "outbox": {"ram": [n[4], n[5]], "persistent": [n[6], n[7]]},
         "oldest_undelivered_s": n[10], "dropped_total": n[11], "fallbacks_total": n[12], "write_failures": n[13]}
    if n[0] > 0:
        o["journal"] = {"slots": n[0], "free": n[1], "blocked": n[2], "evicted_unretired": n[3]}
    if n[9] > 0:
        o["budget"] = {"left": n[8], "per_hour": n[9]}
    o["degraded"] = [DEGRADED_BITS[i] for i in range(len(DEGRADED_BITS)) if n[14] & (1 << i)]
    return o


# --- encoders (relay -> device) ----------------------------------------------------------------------------------


def _write_recheck(s, b, items):
    if not isinstance(items, list) or len(items) > 255:
        raise FrameError("at most 255 recheck items per frame")
    _u8(b, len(items))
    for it in items:
        cid = it.get("id") or ""
        seq = _clamp(it.get("seq"), 0xFFFFFFFF)
        _u32(b, seq)
        _u32(b, _clamp(it.get("generation"), 0xFFFFFFFF))
        _u32(b, _clamp(it.get("boot"), 0xFFFFFFFF))
        b.extend(command_key(cid))
        tr = _code(TRACKING, it.get("tracking"))
        _u8(b, tr if tr > 0 else 0)
        s.remember(seq, cid, -1, -1)


def _enc_welcome(s, b, m):
    t = s._t()
    gen = _clamp(m.get("generation"), 0xFFFFFFFF)
    s.gen = gen
    lim = m.get("limits") or {}
    acc = m.get("accepted") or {}
    pend = m.get("pending") or {}
    unav = m.get("unavailable") or {}
    _u32(b, _clamp(m.get("epoch"), 0xFFFFFFFF))
    _u32(b, gen)
    _u16(b, _clamp(m.get("heartbeat_s"), 0xFFFF))
    _u16(b, _clamp(m.get("queued"), 0xFFFF))
    _u8(b, 1 if m.get("recheck_more") is True else 0)
    for k in ("events_per_s", "event_burst", "replay_per_s", "replay_burst", "event_window"):
        _u8(b, _clamp(lim.get(k), 255))
    res = [t.by_index[i] for i in sorted(t.by_index)]
    _u8(b, len(res))
    un = []
    for r in res:
        a = _ids(r, acc.get(r.key) or ())
        p = _ids(r, pend.get(r.key) or ())
        _u8(b, 1 if r.key in acc else 0)
        _u8(b, len(a))
        b.extend(bytes(a))
        _u8(b, len(p))
        b.extend(bytes(p))
        u = unav.get(r.key) or {}
        for name in u:
            c = Table.find(r.cmds, 1, name)
            if c is not None:
                code = _code(UNAVAILABLE, u[name])
                un.append((r.index, c[0], code if code > 0 else 1))
    un.sort()
    _u8(b, len(un))
    for x in un:
        _u8(b, x[0])
        _u8(b, x[1])
        _u8(b, x[2])
    _write_recheck(s, b, m.get("recheck") or [])
    jack = m.get("journal_ack") or []
    if len(jack) > 255:
        raise FrameError("at most 255 journal_ack seqs in a welcome")
    _u8(b, len(jack))
    for q in jack:
        _u32(b, _clamp(q, 0xFFFFFFFF))
    mcp = _int(lim.get("mcp_frame_bytes"))
    if mcp is not None and mcp != 65536:
        _write_intmap(b, {1: mcp})


def _ids(r, names):
    out = []
    for n in names:
        c = Table.find(r.cmds, 1, n)
        if c is not None:
            out.append(c[0])
    out.sort()
    return out


def _enc_command(s, b, m):
    r = s.resource(m.get("resource"))
    c = Table.find(r.cmds, 1, m.get("command"))
    if c is None:
        raise FrameError("command %s is not in the session's numbering" % m.get("command"))
    cid = m.get("id") or ""
    seq = _clamp(m.get("seq"), 0xFFFFFFFF)
    args = bytearray()
    encode_value(args, c[2], m.get("args"))
    flags = 0
    if m.get("journal") is True:
        flags |= 1
    if m.get("order") == "latest":
        flags |= 2
    _u32(b, seq)
    _u32(b, _clamp(m.get("epoch"), 0xFFFFFFFF))
    b.extend(command_key(cid))
    _u16(b, _clamp(m.get("ttl_ms"), 0xFFFF))
    _u8(b, r.index)
    _u8(b, c[0])
    _u8(b, flags)
    b.extend(args)
    s.remember(seq, cid, r.index, c[0])


def _enc_recheck(s, b, m):
    _u8(b, 1 if m.get("more") is True else 0)
    _write_recheck(s, b, m.get("items"))


def _enc_journal_ack(s, b, m):
    seqs = m.get("seqs")
    if not isinstance(seqs, list) or len(seqs) > 255:
        raise FrameError("journal_ack seqs (at most 255)")
    _u8(b, len(seqs))
    for q in seqs:
        _u32(b, _clamp(q, 0xFFFFFFFF))


def _enc_desired(s, b, m):
    r = s.resource(m.get("resource"))
    _u8(b, r.index)
    encode_value(b, r.state, m.get("state"))


def _enc_close(s, b, m):
    c = _code(CLOSE_REASONS, m.get("reason"))
    _u8(b, c if c > 0 else 7)
    after = _int(m.get("reconnect_after_ms"))
    if after is not None and after > 0:
        _u8(b, 1)
        _u32(b, _clamp(after, 0xFFFFFFFF))
    else:
        _u8(b, 0)


def _enc_auth(s, b, m):
    _str8(b, m.get("key") or "")


def _enc_event_ack(s, m):
    # Records of different (generation, boot) need separate frames; acks are ranges (first hseq, count).
    groups = {}
    order = []

    def get(g, bt):
        k = (g, bt)
        if k not in groups:
            groups[k] = ([], [])
            order.append(k)
        return groups[k]

    for rid in m.get("ids") or ():
        k = parse_rid(rid)
        if k is None:
            raise FrameError("event_ack id %s" % rid)
        get(k[0], k[1])[0].append(k[2])
    for it in m.get("refused") or ():
        k = parse_rid(it.get("id"))
        if k is None:
            raise FrameError("event_ack refused id %s" % it.get("id"))
        get(k[0], k[1])[1].append((k[2], error_code(it.get("code"))))
    frames = []
    for k in order:
        hseqs, refused = groups[k]
        hseqs.sort()
        ranges = []
        for h in hseqs:
            if ranges and ranges[-1][0] + ranges[-1][1] == h and ranges[-1][1] < 255:
                ranges[-1][1] += 1
            elif not ranges or ranges[-1][0] + ranges[-1][1] - 1 != h:
                ranges.append([h, 1])
        if len(ranges) > 255 or len(refused) > 255:
            raise FrameError("too many event_ack entries")
        b = _start(_OP_EVENT_ACK)
        full = k[0] != s.gen or k[1] != s.boot
        _u8(b, 1 if full else 0)
        if full:
            _u32(b, k[0])
            _u32(b, k[1])
        _u8(b, len(ranges))
        for first, count in ranges:
            _u32(b, first)
            _u8(b, count)
        _u8(b, len(refused))
        for h, code in refused:
            _u32(b, h)
            _u8(b, code)
        frames.append(_finish(b))
    if not frames:
        b = _start(_OP_EVENT_ACK)
        b.extend(b"\x00\x00\x00")
        frames.append(_finish(b))
    return frames


# --- decoders (device -> relay) ----------------------------------------------------------------------------------


def _dec_hello(s, r, o):
    ver = r.u8()
    if ver != CODEC_VERSION:
        raise FrameError("codec_version %d (this codec is %d)" % (ver, CODEC_VERSION))
    flags = r.u8()
    hb = r.u16()
    max_rx = r.u16()
    boot = r.u32()
    gen = r.u32()
    s.boot = boot
    o["heartbeat_s"] = hb
    o["max_rx"] = max_rx
    dev = {"boot": boot, "generation": gen}
    if flags & 1:
        num = r.u32()
        ver = r.u16()
        o["profile"] = {"number": num, "version": ver, "hash": _hex(bytes(r.take(8)))}
    if flags & 3 == 3 or flags & 3 == 0:
        raise FrameError("a hello carries a profile or capabilities")
    feats = []
    for bit, name in ((4, "journal"), (8, "outbox"), (16, "rekey"), (32, "ota")):
        if flags & bit:
            feats.append(name)
    rest = r.rest()
    tail = {}
    if len(rest):
        tail = decode_cbor(rest)
        if not isinstance(tail, dict):
            raise FrameError("hello tail is not a map")
    for k in tail:
        v = tail[k]
        if k == 1:
            o["fw"] = v if isinstance(v, str) else ""
        elif k == 2:
            dev["lib"] = v if isinstance(v, str) else ""
        elif k == 3:
            if isinstance(v, list) and len(v) == 2:
                dev["journal"] = {"id": "%08x" % (_int(v[0]) or 0), "slots": v[1]}
        elif k == 4:
            if isinstance(v, list) and len(v) == 2:
                dev["outbox"] = {"ram": v[0], "persistent": v[1]}
        elif k == 5:
            dev["storage"] = storage_object(v)
        elif k == 6:
            dev["hardware_id"] = v if isinstance(v, str) else ""
        elif k == 7:
            o["ota"] = json_value(v, 0)
        elif k == 8:
            from json import loads

            try:
                o["capabilities"] = loads(v)
            except Exception:
                raise FrameError("capabilities are not JSON")
        elif k == 9:
            o["limits"] = {"mcp_frame_bytes": v}
        elif k == 10:
            for f in v if isinstance(v, list) else ():
                if isinstance(f, str):
                    feats.append(f)
        elif k == 11:
            dev["ota"] = json_value(v, 0)
        elif k == 12:
            x = json_value(v, 0)
            if isinstance(x, dict):
                for kk in x:
                    if kk not in dev:
                        dev[kk] = x[kk]
    if flags & 2 and o.get("capabilities") is None:
        raise FrameError("the hello says capabilities but carries none")
    feats.sort()
    dev["features"] = feats
    if "fw" not in o:
        o["fw"] = ""
    o["device"] = dev


def _answer_id(s, o, seq):
    ref = s.ref(seq)
    o["id"] = ref[0] if ref is not None and ref[0] else ""
    o["seq"] = seq
    return ref


def _dec_answer(s, r, o, outcome):
    seq = r.u32()
    ri = r.u8()
    ci = r.u8()
    if outcome:
        o["status"] = _name(OUTCOME_STATUS, r.u8())
        flags = r.u8()
        if flags & 4:
            o["resolved"] = True
        if flags & 128:
            o["interrupted"] = True
    else:
        flags = r.u8()
        o["status"] = "failed" if flags & 3 == 1 else "done"
        o["replayed"] = bool(flags & 4)
    if flags & 8:
        o["recorded"] = False
    if flags & 16:
        o["result_truncated"] = True
    if flags & 32:
        o["error"] = r.str8()
    result = r.rest() if flags & 64 else None
    ref = _answer_id(s, o, seq)
    if ref is not None and ref[1] >= 0 and ri == 255:
        ri, ci = ref[1], ref[2]
    if result is not None:
        try:
            o["result"] = decode_value(_cmd_spec(s, (None, ri, ci), True), result)
        except (FrameError, ValueError):
            # An undecodable result (a late answer whose command this session cannot type) is dropped, not the
            # answer: the status is what reconciliation needs.
            o["result_truncated"] = True


def _dec_ack(s, r, o):
    _dec_answer(s, r, o, False)


def _dec_outcome(s, r, o):
    _dec_answer(s, r, o, True)


def _dec_stage(s, r, o):
    seq = r.u32()
    o["stage"] = _name(STAGES, r.u8())
    _answer_id(s, o, seq)


def _lookup_event(s, r):
    res = s._t().by_index.get(r.u8())
    ev = Table.find(res.evs, 0, r.u8()) if res is not None else None
    if ev is None:
        raise FrameError("an unknown resource or event id")
    return res, ev


def _dec_event(s, r, o):
    flags = r.u8()
    o["id"] = _read_rid(r, flags, s)
    res, ev = _lookup_event(s, r)
    o["resource"] = res.key
    o["event"] = ev[1]
    o["replay"] = bool(flags & 2)
    _read_time(r, flags, o)
    if flags & 32:
        o["key"] = r.str8()
    payload = r.rest() if flags & 64 else b""
    o["payload"] = decode_value(ev[2], payload)


def _dec_dropped(s, r, o):
    flags = r.u8()
    o["id"] = _read_rid(r, flags, s)
    res, ev = _lookup_event(s, r)
    o["resource"] = res.key
    o["event"] = ev[1]
    o["replay"] = bool(flags & 2)
    _read_time(r, flags, o)
    o["reason"] = _name(DROP_REASONS, r.u8())
    o["count"] = r.u32()
    o["ranges"] = [[r.u32(), r.u32()] for _ in range(r.u8())]


def _dec_state(s, r, o):
    flags = r.u8()
    res = s._t().by_index.get(r.u8())
    if res is None:
        raise FrameError("state of an unknown resource index")
    o["resource"] = res.key
    if flags & 64:
        o["history"] = True
        o["id"] = _read_rid(r, flags, s)
        o["replay"] = bool(flags & 2)
    else:
        o["sseq"] = r.u32()
    _read_time(r, flags, o)
    o["state"] = decode_value(res.state, r.rest())


def _dec_sleep(s, r, o):
    o["for_s"] = r.u32()


def _dec_health(s, r, o):
    o["storage"] = storage_object(decode_cbor(r.rest()))


def _dec_auth(s, r, o):
    o["key"] = r.str8()


_PEER_ENCODERS = {
    _OP_WELCOME: _enc_welcome, _OP_COMMAND: _enc_command, _OP_RECHECK: _enc_recheck, _OP_JOURNAL_ACK: _enc_journal_ack,
    _OP_DESIRED: _enc_desired, _OP_CLOSE: _enc_close, _OP_AUTH: _enc_auth,
}
_PEER_DECODERS = {
    _OP_HELLO: _dec_hello, _OP_ACK: _dec_ack, _OP_OUTCOME: _dec_outcome, _OP_STAGE: _dec_stage, _OP_EVENT: _dec_event,
    _OP_EVENTS_DROPPED: _dec_dropped, _OP_STATE: _dec_state, _OP_SLEEP: _dec_sleep, _OP_HEALTH: _dec_health,
    _OP_AUTH: _dec_auth,
}
