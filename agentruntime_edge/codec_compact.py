# AgentRuntime Edge for MicroPython - the compact binary codec, device side (EDGE_COMPACT_PROTOCOL_SPEC.md section 3).
# SPDX-License-Identifier: MIT
#
# Only what a board needs: it encodes the frames a board sends (hello, ack, stage, outcome, error, event,
# events_dropped, state, sleep, health, ping, pong) and decodes the frames it receives (welcome, command, recheck,
# journal_ack, event_ack, desired, close, error, ping, pong). Frames are v2 frames (dicts shaped like the JSON frames)
# on the core's side and binary messages on the wire: a 3-byte header (opcode, big-endian u16 body length),
# fixed-width fields and CBOR values. It follows agentruntime-mcp-go relay/edgecodec, whose golden vectors the tests
# check. The relay's side is not here (tests/relaycodec.py); typed values of a profile are in codec_typed.py.
#
# Written for a small heap: a handful of functions (each costs heap even when frozen), tuples for the code tables, no
# per-session tables. In compact sessions the core puts "seq" (and "resource", "command" in acks) into the frames it
# hands over, so the codec keeps no command memory. The numbering is the core's own resource list (dynamic mode:
# resources by position, commands and events from 1 in declaration order) or the profile's (codec_typed).
import struct

# Module globals cost heap even when the module is frozen, so binascii is imported where it is used and constants
# are plain numbers (nesting depth 16).

# Code tables (spec 3.3, plus 48-50 from agentruntime-mcp-go). Index = code; 0 and unknown codes read as "failed".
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
# The other tables, in one tuple (one global): close reasons, stages, outcome status, tracking, drop reasons,
# unavailable reasons, degraded bits.
CODES = (
    ("", "revoked", "rotated", "replaced", "server_shutdown", "reconfigured", "rekey", "protocol_error",
     "heartbeat_timeout"),
    ("", "received", "executing"),
    ("done", "failed", "executing", "not_executed", "forgotten"),
    ("volatile", "journal"),
    ("overflow", "expired", "sleep"),
    ("", "journal_required", "incompatible_profile"),
    ("budget_low", "budget_exhausted", "journal_full", "storage_failed", "outbox_full"),
)


class FrameError(ValueError):
    """A frame the codec cannot read or write."""


def write(b, v, d=0, major=-1):
    """Appends a JSON-shaped value (and bytes) to b as CBOR: text-keyed maps in sorted key order, floats as the
    shortest exact single or double. With major >= 0 it writes only an item head (major type, argument v)."""
    if major >= 0 or (isinstance(v, int) and not isinstance(v, bool)):
        if major < 0:
            major = 0 if v >= 0 else 1
            v = v if v >= 0 else -1 - v
        if v >> 64:
            raise FrameError("int range")
        m = major << 5
        if v < 24:
            b.append(m | v)
        elif v < 0x100:
            b.append(m | 24)
            b.append(v)
        elif v < 0x10000:
            b.append(m | 25)
            b.extend(struct.pack(">H", v))
        elif v < 0x100000000:
            b.append(m | 26)
            b.extend(struct.pack(">I", v))
        else:
            b.append(m | 27)
            b.extend(struct.pack(">Q", v))
    elif d > 16:
        raise FrameError("too deep")
    elif v is None:
        b.append(0xF6)
    elif v is True or v is False:
        b.append(0xF5 if v else 0xF4)
    elif isinstance(v, float):
        try:
            s = struct.pack(">f", v)
            if struct.unpack(">f", s)[0] == v or v != v:
                b.append(0xFA)
                b.extend(s)
                return
        except OverflowError:
            pass
        b.append(0xFB)
        b.extend(struct.pack(">d", v))
    elif isinstance(v, (str, bytes, bytearray)):
        e = v.encode() if isinstance(v, str) else v
        write(b, len(e), 0, 3 if isinstance(v, str) else 2)
        b.extend(e)
    elif isinstance(v, (list, tuple)):
        write(b, len(v), 0, 4)
        for x in v:
            write(b, x, d + 1)
    elif isinstance(v, dict):
        write(b, len(v), 0, 5)
        for k in sorted(v):
            if not isinstance(k, str):
                raise FrameError("bad map key")
            write(b, k, d + 1)
            write(b, v[k], d + 1)
    else:
        raise FrameError("bad value")


def read(b, p=0, d=0, j=False, one=True):
    """One CBOR item from b: the value (one=True, the item must fill b) or (value, next position). j=True gives a
    JSON value (bytes as base64, text keys only); otherwise bytes stay bytes and map keys are unsigned ints or text."""
    try:
        if d > 16:
            raise FrameError("too deep")
        c = b[p]
        p += 1
        mj = c >> 5
        ai = c & 0x1F
        if ai < 24:
            n = ai
        elif ai < 28:
            w = 1 << (ai - 24)
            if p + w > len(b):
                raise FrameError("bad CBOR")
            n = int.from_bytes(bytes(b[p : p + w]), "big")
            p += w
        else:
            raise FrameError("bad CBOR")
        if mj == 0:
            v = n
        elif mj == 1:
            if n >> 63:
                raise FrameError("bad CBOR")
            v = -1 - n
        elif mj == 2 or mj == 3:
            if p + n > len(b):
                raise FrameError("bad CBOR")
            v = bytes(b[p : p + n])
            p += n
            if mj == 3:
                v = v.decode()
            elif j:
                from binascii import b2a_base64

                v = b2a_base64(v).decode().strip()
        elif mj == 4 or mj == 5:
            if n > len(b):
                raise FrameError("bad CBOR")
            v = [] if mj == 4 else {}
            for _ in range(n):
                x, p = read(b, p, d + 1, j, False)
                if mj == 4:
                    v.append(x)
                    continue
                if isinstance(x, bool) or not (isinstance(x, str) or (not j and isinstance(x, int) and x >= 0)) or (
                        x in v):
                    raise FrameError("bad map key")
                v[x], p = read(b, p, d + 1, j, False)
        elif mj == 7 and (20 <= ai <= 22):
            v = None if ai == 22 else ai == 21
        elif mj == 7 and ai == 25:  # half precision
            e = (n >> 10) & 0x1F
            f = n & 0x3FF
            if e == 0:
                v = f * 2.0 ** -24
            elif e == 31:
                v = float("inf") if f == 0 else float("nan")
            else:
                v = (1 + f / 1024) * 2.0 ** (e - 15)
            v = -v if n & 0x8000 else v
        elif mj == 7 and ai >= 26:
            v = struct.unpack(">f" if ai == 26 else ">d", struct.pack(">I" if ai == 26 else ">Q", n))[0]
        else:
            raise FrameError("bad CBOR")
        if j and isinstance(v, float) and v - v != 0:
            raise FrameError("bad value")
    except IndexError:
        raise FrameError("bad CBOR")
    if not one:
        return v, p
    if p != len(b):
        raise FrameError("bad CBOR")
    return v


class Compact:
    """The compact codec for the protocol core. Frames go out as binary WebSocket messages.

    res: the numbering, a list by resource index of objects with key, _commands and _events (items with a name, in id
    order from 1) and, with a profile, specs (codec_typed). gen and boot: the session's generation (from the welcome)
    and boot (from the hello); record ids of another generation or boot carry them."""

    binary = True

    def __init__(self):
        self.res = None
        self.gen = 0
        self.boot = 0

    def hello(self, d, caps):
        if caps is not None:
            d["capabilities"] = caps
        return self.encode(d)

    def _num(self, key, items=None, name=None):
        # (resource index, resource) of key, or with items: the 1-based id of name in that list (0: none).
        if items is not None:
            for i in range(len(items)):
                if items[i] and items[i].name == name:
                    return i + 1
            return 0
        r = self.res or ()
        for i in range(len(r)):
            if r[i] and r[i].key == key:
                return i, r[i]
        raise FrameError("not numbered: %s" % key)

    def encode(self, m):
        """One v2 frame (a dict, or JSON text) as a compact frame (a bytearray)."""
        if isinstance(m, str):
            from json import loads

            m = loads(m)
        t = m["type"]
        b = bytearray(3)
        pk = struct.pack
        val = 0  # (resource, spec key, value) appended at the end
        if t == "ping" or t == "pong":
            op = 3 if t == "ping" else 4
        elif t == "ack" or t == "outcome" or t == "stage":
            seq = m.get("seq")
            if not isinstance(seq, int):
                raise FrameError("unknown command %s" % m.get("id"))
            b.extend(pk(">I", seq))
            if t == "stage":
                op = 0x12
                b.append(CODES[1].index(m["stage"]))
            else:
                ri, ci, r = 255, 255, None
                if m.get("resource") is not None:
                    try:
                        ri, r = self._num(m["resource"])
                        ci = self._num(0, r._commands, m.get("command")) or 255
                    except FrameError:
                        pass
                b.append(ri)
                b.append(ci)
                fl = (8 if m.get("recorded") is False else 0) | (16 if m.get("result_truncated") is True else 0)
                if t == "ack":
                    op = 0x11
                    fl |= (1 if m.get("status") == "failed" else 0) | (4 if m.get("replayed") is True else 0)
                else:
                    op = 0x13
                    b.append(CODES[2].index(m["status"]))
                    fl |= (4 if m.get("resolved") is True else 0) | (128 if m.get("interrupted") is True else 0)
                e = m.get("error")
                if e is not None and not (isinstance(e, str) and e):
                    from json import dumps

                    e = dumps(e)
                if e:
                    fl |= 32
                if m.get("result") is not None:
                    fl |= 64
                    val = (r, ("r", ci), m["result"])
                b.append(fl)
                if e:
                    e = e.encode()[:255]
                    b.append(len(e))
                    b.extend(e)
        elif t == "error":
            op = 6
            c = m.get("code")
            c = "invalid_frame" if c == "invalid_json" else ("unknown_type" if c == "unsupported_frame" else c)
            b.append(ERRORS.index(c) if c in ERRORS and c else 31)
            b.append(0)
            cid = m.get("id")
            p = cid.split(".") if isinstance(cid, str) else ()
            if len(p) == 3 and all(x.isdigit() and len(x) <= 10 for x in p):
                g, bt = int(p[0]), int(p[1])
                b[4] = 2
                b.append(0 if g == self.gen and bt == self.boot else 1)
                if b[-1]:
                    b.extend(pk(">II", g, bt))
                b.extend(pk(">I", int(p[2])))
            elif isinstance(m.get("seq"), int):
                b[4] = 1
                b.extend(pk(">I", m["seq"]))
            ra = m.get("retry_after_ms")
            if isinstance(ra, int) and ra > 0:
                b[4] |= 4
                b.extend(pk(">I", ra))
            msg = m.get("message")
            if isinstance(msg, str) and msg:
                b[4] |= 8
                e = msg.encode()[:255]
                b.append(len(e))
                b.extend(e)
        elif t == "event" or t == "events_dropped" or t == "state":
            ri, r = self._num(m["resource"])
            b.append(0)
            fl = 0
            if t == "state":
                op = 0x23
                b.append(ri)
                if m.get("history") is not True:
                    b.extend(pk(">I", m.get("sseq") or 0))
                    rid = None
                else:
                    fl = 64
                    rid = m["id"]
            else:
                op = 0x20 if t == "event" else 0x22
                ei = self._num(0, r._events, m.get("event"))
                if not ei:
                    raise FrameError("not numbered: %s" % m.get("event"))
                rid = m["id"]
            if rid is not None:  # a record id: hseq, with generation and boot when they are not the session's
                p = rid.split(".")
                g, bt, h = int(p[0]), int(p[1]), int(p[2])
                if g != self.gen or bt != self.boot:
                    fl |= 1
                    b.extend(pk(">II", g, bt))
                b.extend(pk(">I", h))
                if m.get("replay") is True:
                    fl |= 2
            if t != "state":
                b.append(ri)
                b.append(ei)
            ts = m.get("ts")  # bit3 ts, bit2 age_ms, bit4 time unknown; age 0 = a live record (no field)
            age = m.get("age_ms")
            if isinstance(ts, int) and not isinstance(ts, bool):
                fl |= 8
                b.extend(pk(">Q", ts))
            elif isinstance(age, int) and not isinstance(age, bool):
                if age > 0:
                    fl |= 4
                    b.extend(pk(">I", age))
            else:
                fl |= 16
            if t == "event":
                k = m.get("key")
                if k:
                    fl |= 32
                    k = k.encode()[:255]
                    b.append(len(k))
                    b.extend(k)
                val = (r, ("e", ei), m.get("payload") or {})
            elif t == "state":
                val = (r, "s", m.get("state") or {})
            else:
                rg = m["ranges"]
                b.append(CODES[4].index(m["reason"]))
                b.extend(pk(">IB", m.get("count") or 0, len(rg)))
                for x in rg:
                    b.extend(pk(">II", x[0], x[1]))
            b[3] = fl
        elif t == "hello":
            op = 1
            dev = m.get("device") or {}
            fe = dev.get("features") or ()
            prof = m.get("profile")
            caps = m.get("capabilities")
            if (prof is None) == (caps is None):
                raise FrameError("bad hello")
            self.boot = dev.get("boot") or 0
            b.extend(pk(">BBHHII", 1, (1 if prof is not None else 2) | (4 if "journal" in fe else 0) | (
                8 if "outbox" in fe else 0) | (16 if "rekey" in fe else 0) | (32 if "ota" in fe else 0),
                m.get("heartbeat_s") or 0, m.get("max_rx") or 0, self.boot, dev.get("generation") or 0))
            if prof is not None:
                from binascii import unhexlify

                h = prof["hash"]
                h = unhexlify(h.encode() if isinstance(h, str) else h)
                if len(h) != 8:
                    raise FrameError("bad hello")
                b.extend(pk(">IH", prof["number"], prof["version"]))
                b.extend(h)
            if caps is not None and not isinstance(caps, str):
                from json import dumps

                caps = dumps(caps)
            j = dev.get("journal")
            o = dev.get("outbox")
            tail = (m.get("fw") or None, dev.get("lib") or None, j and [int(j["id"], 16), j["slots"]],
                    o and [o["ram"], o["persistent"]], dev.get("storage"), dev.get("hardware_id") or None, None, caps,
                    None, [x for x in fe if x not in ("journal", "outbox", "rekey", "ota")] or None)
            write(b, len([x for x in tail if x is not None]), 0, 5)
            for k in range(len(tail)):
                if tail[k] is not None:
                    write(b, k + 1)
                    write(b, _storage(tail[k]) if k == 4 else tail[k])
        elif t == "health":
            op = 8
            write(b, _storage(m["storage"]))
        elif t == "sleep":
            op = 7
            b.extend(pk(">I", m.get("for_s") or 0))
        else:
            raise FrameError("no layout for %s" % t)
        if val:
            r, k, v = val
            if not isinstance(v, dict):
                raise FrameError("not a map")
            sp = getattr(r, "specs", None) if r else None
            at = len(b)
            if sp:
                from .codec_typed import encode_typed

                encode_typed(b, sp.get(k), v)
            elif v:
                write(b, v)
            if t == "event" and len(b) > at:
                b[3] |= 64
        n = len(b) - 3
        if n > 0xFFFE:
            raise FrameError("frame too long")
        b[0] = op
        b[1] = n >> 8
        b[2] = n & 0xFF
        return b

    def decode(self, f, log):
        """One compact frame as its v2 frame (a dict); None (logged) when it cannot be read; False when its length
        is wrong (the connection must close: spec 3.1)."""
        if len(f) < 3:
            return False
        op = f[0]
        n = (f[1] << 8) | f[2]
        if n == 0xFFFF:
            if op != 0x40 and op != 0x41 or len(f) < 7:
                return False
            n = struct.unpack_from(">I", f, 3)[0] + 4
        if len(f) - 3 != n:
            return False
        b = memoryview(f)[3:]
        up = struct.unpack_from
        from binascii import hexlify

        o = {"v": 2}
        res = self.res or ()
        try:
            if op == 3 or op == 4:
                if len(b):
                    raise FrameError("bad length")
                o["type"] = "ping" if op == 3 else "pong"
            elif op == 0x10:
                seq, ep, ttl, ri, ci, fl = up(">II8xHBBB", b, 0)
                r = res[ri] if ri < len(res) else None
                c = r._commands[ci - 1] if r and 0 < ci <= len(r._commands) else None
                if c is None:
                    raise FrameError("not numbered")
                sp = getattr(r, "specs", None)
                try:
                    if sp:
                        from .codec_typed import decode_typed

                        a = decode_typed(sp.get(("a", ci)), b[21:])
                    else:
                        a = read(b[21:], j=True) if len(b) > 21 else {}
                        if not isinstance(a, dict):
                            raise FrameError("not a map")
                except FrameError:
                    a = False  # the core refuses it invalid_args (not executed)
                o.update(type="command", id=hexlify(bytes(b[8:16])).decode(), seq=seq, epoch=ep, resource=r.key,
                         command=c.name, args=a, ttl_ms=ttl)
                if fl & 1:
                    o["journal"] = True
                if fl & 2:
                    o["order"] = "latest"
            elif op == 0x21:
                g, bt, p = self.gen, self.boot, 1
                if b[0] & 1:
                    g, bt = up(">II", b, 1)
                    p = 9
                ids = []
                for _ in range(b[p]):
                    h, k = up(">IB", b, p + 1)
                    p += 5
                    for x in range(k):
                        ids.append("%d.%d.%d" % (g, bt, (h + x) & 0xFFFFFFFF))
                ref = []
                q = p + 1
                for x in range(b[q]):
                    h, k = up(">IB", b, q + 1 + 5 * x)
                    ref.append({"id": "%d.%d.%d" % (g, bt, h), "code": ERRORS[k] if 0 < k < len(ERRORS) else "failed"})
                if q + 1 + 5 * b[q] != len(b):
                    raise FrameError("bad length")
                o.update(type="event_ack", ids=ids, refused=ref)
            elif op == 0x02 or op == 0x14:
                if op == 0x02:
                    ep, g, hb, q, fl = up(">IIHHB", b, 0)
                    self.gen = g
                    lim = {"mcp_frame_bytes": 65536}
                    for i in range(5):
                        lim[("events_per_s", "event_burst", "replay_per_s", "replay_burst", "event_window")[i]] = (
                            b[13 + i])
                    acc = {}
                    pend = {}
                    un = {}
                    p = 18
                    for i in range(b[18]):  # each: u8 flags, u8 n, n x cmd (accepted), u8 n, n x cmd (pending)
                        r = res[i] if i < len(res) else None
                        cs = r._commands if r else ()
                        rf = b[p + 1]
                        p += 2
                        for k in (0, 1):
                            ids = [cs[c - 1].name for c in b[p + 1 : p + 1 + b[p]] if 0 < c <= len(cs) and cs[c - 1]]
                            if r and (rf & 1 if k == 0 else ids):
                                (acc if k == 0 else pend)[r.key] = ids
                            p += 1 + b[p]
                        p -= 1
                    p += 2
                    for _ in range(b[p - 1]):  # unavailable: u8 res, u8 cmd, u8 reason
                        ri, ci, why = b[p], b[p + 1], b[p + 2]
                        p += 3
                        r = res[ri] if ri < len(res) else None
                        if r and 0 < ci <= len(r._commands) and r._commands[ci - 1]:
                            un.setdefault(r.key, {})[r._commands[ci - 1].name] = CODES[5][why] if why < 3 else ""
                else:
                    fl = b[0]
                    p = 1
                items = []
                for x in range(b[p]):  # recheck items: u32 seq, generation, boot, 8 bytes ck, u8 tracking
                    seq, g2, bt2 = up(">III", b, p + 1 + 21 * x)
                    k = p + 13 + 21 * x
                    items.append({"id": hexlify(bytes(b[k : k + 8])).decode(), "seq": seq, "generation": g2,
                                  "boot": bt2, "tracking": CODES[3][b[k + 8]] if b[k + 8] < 2 else ""})
                p += 1 + 21 * b[p]
                if op == 0x14:
                    if p != len(b):
                        raise FrameError("bad length")
                    o.update(type="recheck", more=bool(fl & 1), items=items)
                else:
                    ja = [up(">I", b, p + 1 + 4 * x)[0] for x in range(b[p])]
                    p += 1 + 4 * b[p]
                    eid = ""
                    if p < len(b):
                        tl = read(b[p:])
                        if isinstance(tl, dict):
                            if tl.get(1) is not None:
                                lim["mcp_frame_bytes"] = tl[1]
                            if isinstance(tl.get(2), str):
                                eid = tl[2]
                    o.update(type="welcome", endpoint_id=eid, epoch=ep, generation=g, heartbeat_s=hb, queued=q,
                             accepted=acc, pending=pend, limits=lim)
                    if un:
                        o["unavailable"] = un
                    if items:
                        o["recheck"] = items
                        o["recheck_more"] = bool(fl & 1)
                    if ja:
                        o["journal_ack"] = ja
            elif op == 0x15:
                if 1 + 4 * b[0] != len(b):
                    raise FrameError("bad length")
                o.update(type="journal_ack", seqs=[up(">I", b, 1 + 4 * x)[0] for x in range(b[0])])
            elif op == 0x24:
                r = res[b[0]] if b[0] < len(res) else None
                if not r:
                    raise FrameError("not numbered")
                sp = getattr(r, "specs", None)
                if sp:
                    from .codec_typed import decode_typed

                    st = decode_typed(sp.get("s"), b[1:])
                else:
                    st = read(b[1:], j=True) if len(b) > 1 else {}
                o.update(type="desired", resource=r.key, state=st)
            elif op == 0x05:
                o.update(type="close", reason=CODES[0][b[0]] if b[0] < len(CODES[0]) else "")
                if b[1] & 1:
                    o["reconnect_after_ms"] = up(">I", b, 2)[0]
            elif op == 0x06:
                o.update(type="error", code=ERRORS[b[0]] if 0 < b[0] < len(ERRORS) else "failed", message="")
                fl = b[1]
                p = 2
                if fl & 1:
                    o["seq"] = up(">I", b, p)[0]
                    p += 4
                if fl & 2:
                    g, bt = self.gen, self.boot
                    if b[p] & 1:
                        g, bt = up(">II", b, p + 1)
                        p += 8
                    o["id"] = "%d.%d.%d" % (g, bt, up(">I", b, p + 1)[0])
                    p += 5
                if fl & 4:
                    o["retry_after_ms"] = up(">I", b, p)[0]
                    p += 4
                if fl & 8:
                    o["message"] = bytes(b[p + 1 : p + 1 + b[p]]).decode()
            else:
                o["type"] = "0x%02x" % op  # not a frame a board needs (OTA, rekey, MCP, or unknown): ignored
        except Exception as e:  # FrameError, or a short or malformed body (IndexError, struct errors, ...)
            log("compact frame 0x%02x ignored: %s" % (op, e))
            return None
        return o


def _storage(st):
    # The v2 storage block as the positional array (spec 3.5.1).
    j = st.get("journal") or {}
    bu = st.get("budget") or {}
    ob = st.get("outbox") or {}
    bits = 0
    for x in st.get("degraded") or ():
        if x in CODES[6]:
            bits |= 1 << CODES[6].index(x)
    out = [st.get("persistent") is True]
    for v in (j.get("slots"), j.get("free"), j.get("blocked"), j.get("evicted_unretired"), ob["ram"][0],
              ob["ram"][1], ob["persistent"][0], ob["persistent"][1], bu.get("left"), bu.get("per_hour"),
              st.get("oldest_undelivered_s"), st.get("dropped_total"), st.get("fallbacks_total"),
              st.get("write_failures")):
        out.append(v if isinstance(v, int) and v > 0 else 0)
    out.append(bits)
    return out
