# AgentRuntime Edge for MicroPython - the relay's side of the compact codec: encode welcome, command, recheck,
# journal_ack, event_ack, desired, close and auth; decode hello, ack, stage, outcome, event, drop report, state,
# sleep, health and auth. A device never needs these; tests and tools (a local relay, the golden vectors) do, so
# codec_compact.Session imports this module on first use.
# SPDX-License-Identifier: MIT
from .codec_compact import (
    FrameError,
    Table,
    _start,
    _finish,
    _u8,
    _u16,
    _u32,
    _str8,
    _clamp,
    _int,
    _code,
    _name,
    _hex,
    _read_rid,
    _read_time,
    _recheck_items,
    _cmd_spec,
    _write_intmap,
    decode_cbor,
    json_value,
    encode_value,
    decode_value,
    DEGRADED_BITS,
    parse_rid,
    command_key,
    error_code,
    CLOSE_REASONS,
    STAGES,
    OUTCOME_STATUS,
    TRACKING,
    DROP_REASONS,
    UNAVAILABLE,
    _Rd,
    CODEC_VERSION,
    MAP_FRAMES,
    write_generic,
)

try:
    from micropython import const
except ImportError:  # CPython

    def const(x):
        return x


_OP_HELLO = const(0x01)
_OP_WELCOME = const(0x02)
_OP_CLOSE = const(0x05)
_OP_SLEEP = const(0x07)
_OP_HEALTH = const(0x08)
_OP_AUTH = const(0x09)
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


def encode(s, op, m):
    if op == _OP_EVENT_ACK:
        return _enc_event_ack(s, m)
    b = _start(op)
    if op in MAP_FRAMES:
        _encode_map(b, op, m)
    else:
        fn = _ENCODERS.get(op)
        if fn is None:
            raise FrameError("no layout for %s" % m.get("type"))
        fn(s, b, m)
    return [_finish(b)]


def decode(s, op, body, o):
    if op in MAP_FRAMES:
        return _decode_map(op, o["type"], body)
    fn = _DECODERS.get(op)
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


_ENCODERS = {
    _OP_WELCOME: _enc_welcome, _OP_COMMAND: _enc_command, _OP_RECHECK: _enc_recheck, _OP_JOURNAL_ACK: _enc_journal_ack,
    _OP_DESIRED: _enc_desired, _OP_CLOSE: _enc_close, _OP_AUTH: _enc_auth,
}
_DECODERS = {
    _OP_HELLO: _dec_hello, _OP_ACK: _dec_ack, _OP_OUTCOME: _dec_outcome, _OP_STAGE: _dec_stage, _OP_EVENT: _dec_event,
    _OP_EVENTS_DROPPED: _dec_dropped, _OP_STATE: _dec_state, _OP_SLEEP: _dec_sleep, _OP_HEALTH: _dec_health,
    _OP_AUTH: _dec_auth,
}
