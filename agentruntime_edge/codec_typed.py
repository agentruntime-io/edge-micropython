# AgentRuntime Edge for MicroPython - typed values of the compact codec (profile mode): CBOR maps keyed by field
# number, and the fixed positional encoding (spec 6.5 S2): fields in ascending number, big-endian, no keys, a presence
# bitmap (one bit per optional field, the first optional field in the lowest bit of the first byte) before them;
# strings and bytes as u8 length + bytes. codec_compact.py imports it on first use: dynamic-mode boards never load it.
# profile_table() turns a profile's wire table into the numbering the device codec uses.
# SPDX-License-Identifier: MIT
import struct
from binascii import a2b_base64

from .codec_compact import FrameError, write as write_generic, read as _read

MAX_DEPTH = 16


def _b64(b):
    from binascii import b2a_base64

    return b2a_base64(b).decode().strip()


def _head(b, major, n):
    write_generic(b, n, 0, major)


def decode_cbor(b):
    return _read(b)


def json_value(v, depth=0):
    # A decoded value as JSON (bytes as base64; maps need text keys).
    if isinstance(v, bytes):
        return _b64(v)
    if isinstance(v, float) and v - v != 0:
        raise FrameError("bad value")
    if isinstance(v, list):
        return [json_value(x, depth + 1) for x in v]
    if isinstance(v, dict):
        o = {}
        for k in v:
            if not isinstance(k, str):
                raise FrameError("bad map key")
            o[k] = json_value(v[k], depth + 1)
        return o
    return v


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _cint(b, v):
    write_generic(b, v)


def _cfloat(b, v):
    write_generic(b, float(v))


def _ctext(b, s):
    write_generic(b, s)


def encode_typed(b, spec, obj):
    if spec is None:
        raise FrameError("not in the profile")
    typed, enc, fields, mixed = spec
    if enc == "fixed":
        _encode_fixed(b, fields, obj)
    elif obj:
        _write_typed_map(b, fields, obj, mixed, 0)


def decode_typed(spec, b):
    if spec is None:
        raise FrameError("not in the profile")
    typed, enc, fields, mixed = spec
    if enc == "fixed":
        return _decode_fixed(fields, b)
    if len(b) == 0:
        return {}
    m = decode_cbor(b)
    if not isinstance(m, dict):
        raise FrameError("a value must be a CBOR map")
    return _read_typed_map(fields, m, mixed, 0)


_INTS = ("int", "int8", "int16", "int32", "int64")
_UINTS = ("uint", "uint8", "uint16", "uint32", "uint64")
_WIDTH = {"bool": 1, "int8": 1, "uint8": 1, "enum": 1, "int16": 2, "uint16": 2, "int32": 4, "uint32": 4,
          "float32": 4, "int64": 8, "uint64": 8, "float64": 8}
_BITS = {"int8": 8, "int16": 16, "int32": 32, "uint8": 8, "uint16": 16, "uint32": 32}


def _fits(t, v):
    if t in _UINTS:
        return 0 <= v < (1 << _BITS.get(t, 64))
    lim = 1 << (_BITS.get(t, 64) - 1)
    return -lim <= v < lim


def _number(v):
    return (isinstance(v, (int, float))) and not isinstance(v, bool)


def _enum_index(f, v):
    vals = f.get("values") or ()
    if isinstance(v, str):
        for i in range(len(vals)):
            if vals[i] == v:
                return i
    raise FrameError("must be one of %s" % (vals,))


def _bytes_of(f, v):
    if not isinstance(v, str):
        raise FrameError("must be a string")
    if f["type"] == "bytes":
        try:
            return a2b_base64(v)
        except Exception:
            raise FrameError("must be base64")
    return v.encode()


def _write_typed(b, f, v, depth):
    t = f["type"]
    if t == "bool":
        if not isinstance(v, bool):
            raise FrameError("must be a boolean")
        b.append(0xF5 if v else 0xF4)
    elif t in _INTS or t in _UINTS:
        if _int(v) is None or not _fits(t, v):
            raise FrameError("must be an integer in the range of " + t)
        _cint(b, v)
    elif t in ("float", "float32", "float64"):
        if not _number(v):
            raise FrameError("must be a number")
        if t == "float32":
            b.append(0xFA)
            b.extend(struct.pack(">f", v))
        else:
            _cfloat(b, float(v))
    elif t == "string" or t == "bytes":
        e = _bytes_of(f, v)
        ml = f.get("max_len")
        if ml is not None and len(e) > ml:
            raise FrameError("at most %d bytes" % ml)
        _head(b, 3 if t == "string" else 2, len(e))
        b.extend(e)
    elif t == "enum":
        _head(b, 0, _enum_index(f, v))
    elif t == "array":
        it = f.get("items")
        mi = f.get("max_items")
        if not isinstance(v, list) or it is None or (mi is not None and len(v) > mi):
            raise FrameError("must be an array")
        _head(b, 4, len(v))
        for e in v:
            _write_typed(b, it, e, depth + 1)
    elif t == "object":
        if not isinstance(v, dict):
            raise FrameError("must be an object")
        _write_typed_map(b, f.get("fields") or (), v, False, depth + 1)
    else:  # any
        write_generic(b, v, depth + 1)


def _write_typed_map(b, fields, obj, mixed, depth):
    if depth > MAX_DEPTH:
        raise FrameError("value nested deeper than 16")
    names = [f["name"] for f in fields]
    extra = []
    for k in sorted(obj):
        if k not in names:
            if not mixed:
                raise FrameError("%s is not a field" % k)
            extra.append(k)
    n = len(extra)
    for f in fields:
        if f["name"] in obj:
            n += 1
        elif f.get("required"):
            raise FrameError("required field %s is missing" % f["name"])
    _head(b, 5, n)
    for f in fields:
        if f["name"] in obj:
            _head(b, 0, f["n"])
            _write_typed(b, f, obj[f["name"]], depth + 1)
    for k in extra:
        _ctext(b, k)
        write_generic(b, obj[k], depth + 1)


def _read_typed(f, v, depth):
    t = f["type"]
    if t == "bool":
        if not isinstance(v, bool):
            raise FrameError("must be a boolean")
        return v
    if t in _INTS or t in _UINTS:
        if _int(v) is None or not _fits(t, v):
            raise FrameError("must be an integer in the range of " + t)
        return v
    if t in ("float", "float32", "float64"):
        if not _number(v):
            raise FrameError("must be a number")
        return json_value(v, depth)
    if t == "string":
        if not isinstance(v, str):
            raise FrameError("must be text")
        return v
    if t == "bytes":
        if not isinstance(v, bytes):
            raise FrameError("must be a byte string")
        return _b64(v)
    if t == "enum":
        vals = f.get("values") or ()
        if _int(v) is None or not 0 <= v < len(vals):
            raise FrameError("must be one of the enum values")
        return vals[v]
    if t == "array":
        it = f.get("items")
        if not isinstance(v, list) or it is None:
            raise FrameError("must be an array")
        return [_read_typed(it, e, depth + 1) for e in v]
    if t == "object":
        if not isinstance(v, dict):
            raise FrameError("must be a map")
        return _read_typed_map(f.get("fields") or (), v, False, depth + 1)
    return json_value(v, depth + 1)


def _read_typed_map(fields, m, mixed, depth):
    out = {}
    for k in m:
        if isinstance(k, int):
            f = None
            for x in fields:
                if x["n"] == k:
                    f = x
                    break
            if f is None:
                raise FrameError("field %d is not in the profile" % k)
            out[f["name"]] = _read_typed(f, m[k], depth + 1)
        else:
            if not mixed:
                raise FrameError("text key %s in a typed value" % k)
            out[k] = json_value(m[k], depth + 1)
    for f in fields:
        if f.get("required") and f["name"] not in out:
            raise FrameError("required field %s is missing" % f["name"])
    return out


def _encode_fixed(b, fields, obj):
    names = [f["name"] for f in fields]
    for k in obj:
        if k not in names:
            raise FrameError("%s is not a field" % k)
    optional = [f for f in fields if not f.get("required")]
    at = len(b)
    for _ in range((len(optional) + 7) // 8):
        b.append(0)
    for i in range(len(optional)):
        if optional[i]["name"] in obj:
            b[at + i // 8] |= 1 << (i % 8)
    for f in fields:
        nm = f["name"]
        if nm not in obj:
            if f.get("required"):
                raise FrameError("required field %s is missing" % nm)
            continue
        v = obj[nm]
        t = f["type"]
        if t == "bool":
            if not isinstance(v, bool):
                raise FrameError(nm + ": must be a boolean")
            b.append(1 if v else 0)
        elif t in _INTS or t in _UINTS:
            if _int(v) is None or not _fits(t, v):
                raise FrameError(nm + ": must be an integer in the range of " + t)
            w = _WIDTH.get(t, 0)
            if w == 0:
                raise FrameError("type %s has no fixed encoding" % t)
            u = v & ((1 << (8 * w)) - 1)
            for i in range(w - 1, -1, -1):
                b.append((u >> (8 * i)) & 0xFF)
        elif t == "float32" or t == "float64":
            if not _number(v):
                raise FrameError(nm + ": must be a number")
            b.extend(struct.pack(">f" if t == "float32" else ">d", v))
        elif t == "enum":
            b.append(_enum_index(f, v))
        elif t == "string" or t == "bytes":
            e = _bytes_of(f, v)
            ml = f.get("max_len")
            if len(e) > 255 or (ml is not None and len(e) > ml):
                raise FrameError(nm + ": too long")
            b.append(len(e))
            b.extend(e)
        else:
            raise FrameError("type %s has no fixed encoding" % t)


def _f32(x):
    # The shortest decimal that reads back as the same single-precision float (Go's FormatFloat(x, 'g', -1, 32)).
    want = struct.pack(">f", x)
    for p in (6, 7, 8, 9):
        c = float(("%." + str(p) + "g") % x)
        if struct.pack(">f", c) == want:
            return c
    return x


def _decode_fixed(fields, b):
    optional = [f for f in fields if not f.get("required")]
    nb = (len(optional) + 7) // 8
    if len(b) < nb:
        raise FrameError("fixed value shorter than its presence bitmap")
    absent = []
    for i in range(len(optional)):
        if not b[i // 8] & (1 << (i % 8)):
            absent.append(optional[i]["name"])
    p = nb
    out = {}
    for f in fields:
        nm = f["name"]
        if nm in absent:
            continue
        t = f["type"]
        if t == "string" or t == "bytes":
            if p >= len(b) or p + 1 + b[p] > len(b):
                raise FrameError(nm + ": fixed value too short")
            s = bytes(b[p + 1 : p + 1 + b[p]])
            p += 1 + b[p]
            v = _b64(s) if t == "bytes" else s.decode()
        else:
            w = _WIDTH.get(t, 0)
            if w == 0 or p + w > len(b):
                raise FrameError(nm + ": fixed value too short")
            if t == "float32":
                v = _f32(struct.unpack_from(">f", b, p)[0])
            elif t == "float64":
                v = struct.unpack_from(">d", b, p)[0]
            else:
                u = 0
                for i in range(w):
                    u = (u << 8) | b[p + i]
                if t == "bool":
                    if u > 1:
                        raise FrameError(nm + ": a boolean is 0 or 1")
                    v = u == 1
                elif t == "enum":
                    vals = f.get("values") or ()
                    if u >= len(vals):
                        raise FrameError(nm + ": enum index out of range")
                    v = vals[u]
                elif t in _UINTS:
                    v = u
                else:  # signed: sign-extend from the width
                    v = u - (1 << (8 * w)) if u >= (1 << (8 * w - 1)) else u
            p += w
        out[nm] = v
    if p != len(b):
        raise FrameError("fixed value has %d extra bytes" % (len(b) - p))
    return out


def sorted_fields(fs):
    out = []
    for f in fs or ():
        f = dict(f)
        if f.get("fields"):
            f["fields"] = sorted_fields(f["fields"])
        if f.get("items"):
            f["items"] = sorted_fields([f["items"]])[0]
        out.append(f)
    out.sort(key=lambda f: f.get("n", 0))
    return out


def _enc(x):
    return "fixed" if x == "fixed" else "cbor"


class _N:
    # A numbered command or event of a profile: what the device codec reads (.name), like the core's declarations.
    def __init__(self, name):
        self.name = name


class _R:
    # A resource of a profile in the shape the device codec reads (key, _commands, _events by id - 1, specs).
    def __init__(self, key):
        self.key = key
        self._commands = []
        self._events = []
        self.specs = {}


def profile_table(t):
    """A profile's wire table (mode "profile") as the device codec's numbering: a list by resource index."""
    rs = t.get("resources") or ()
    out = [None] * (max([r["index"] for r in rs]) + 1 if rs else 0)
    for r in rs:
        x = _R(r["key"])
        for c in r.get("commands") or ():
            i = c["id"]
            x._commands.extend([None] * (i - len(x._commands)))
            x._commands[i - 1] = _N(c["name"])
            re_ = _enc(c.get("result_encoding"))
            x.specs[("a", i)] = (True, _enc(c.get("args_encoding")), sorted_fields(c.get("args")), False)
            x.specs[("r", i)] = (True, re_, sorted_fields(c.get("result")), re_ == "cbor")
        for e in r.get("events") or ():
            i = e["id"]
            x._events.extend([None] * (i - len(x._events)))
            x._events[i - 1] = _N(e["name"])
            x.specs[("e", i)] = (True, _enc(e.get("encoding")), sorted_fields(e.get("fields")), False)
        if r.get("state"):
            x.specs["s"] = (True, _enc(r.get("state_encoding")), sorted_fields(r["state"]), False)
        out[r["index"]] = x
    return out


def check(core, kind, res, name, value):
    """"" when a command result ("r"), event payload ("e") or state ("s") fits the profile's types, else why not."""
    try:
        r = None
        for x in core._ptable or ():
            if x and x.key == res:
                r = x
        if r is None:
            return "not numbered: %s" % res
        k = "s"
        if kind != "s":
            items = r._commands if kind == "r" else r._events
            i = 0
            for j in range(len(items)):
                if items[j] and items[j].name == name:
                    i = j + 1
            k = (kind, i)
        encode_typed(bytearray(), r.specs.get(k), value if value is not None else {})
        return ""
    except (FrameError, KeyError, TypeError, ValueError) as e:
        return str(e) or "invalid"
