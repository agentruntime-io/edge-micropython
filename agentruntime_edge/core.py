# AgentRuntime Edge for MicroPython - protocol core.
# SPDX-License-Identifier: MIT
#
# Board-independent implementation of the Edge device protocol (version 1), a port of the Arduino library's core
# (edge-arduino, src/edge/EdgeClient.cpp) with the same constants and behaviour: capability document, hello/welcome,
# ping/pong, commands with ack, a dedup window of 32 command ids per resource, ttl_ms, events with keys, state,
# desired state (applied, then reported), answers to welcome.recheck, close handling, reconnect with exponential
# backoff and jitter, and the message limits. It does no network I/O itself: edge.py drives it over a WebSocket.
# It runs on MicroPython and on CPython (for unit tests).
import json

try:
    from time import ticks_ms, ticks_diff
except ImportError:  # CPython
    import time as _time

    def ticks_ms():
        return int(_time.monotonic() * 1000)

    def ticks_diff(a, b):
        return a - b


try:
    from os import urandom as _urandom
except ImportError:  # pragma: no cover
    _urandom = None

VERSION = "0.1.0"

# Protocol constants. They match the Arduino core (EdgeProtocol::k*) and PORTING.md; ports must keep these values.
PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 64 * 1024  # per frame, both directions
MAX_DOCUMENT_BYTES = 128 * 1024  # capability document
MAX_SCHEMA_BYTES = 16 * 1024  # each JSON Schema
MAX_RESOURCES = 32
MAX_COMMANDS = 32  # per resource
MAX_EVENTS = 32  # per resource
JSON_NESTING_LIMIT = 32
DEDUP_WINDOW = 32  # command ids remembered per resource
EVENT_RATE_PER_SECOND = 10
EVENT_BURST = 50
STATE_INTERVAL_MS = 1000  # per resource
BACKOFF_MIN_MS = 1000
BACKOFF_MAX_MS = 60000
IDLE_TIMEOUT_MS = 90000  # no frame from the server (3 missed pings)
CONNECT_TIMEOUT_MS = 30000  # handshake not finished; also no welcome after hello
MAX_QUEUED_COMMANDS = 16
RECEIVE_CAP_BYTES = 16 * 1024  # default largest incoming frame on MicroPython (D24)

# Status values passed to on_status, the same names as the Arduino library's edgeStatusName().
CONNECTING = "connecting"  # a connection attempt started
CONNECTED = "connected"  # socket open, hello sent, waiting for welcome
READY = "ready"  # welcome received; commands, events and state flow
DISCONNECTED = "disconnected"  # the connection dropped; a reconnect is scheduled
UNAUTHORIZED = "unauthorized"  # the server refused the key (HTTP 401); retried with backoff
UNAVAILABLE = "unavailable"  # the server could not check the key (HTTP 503); retried with backoff
REVOKED = "revoked"  # close "revoked": stopped until set_key() changes the key
INVALID_CAPABILITIES = "invalid_capabilities"  # the declarations break the rules; not connecting (see last_error)
SERVER_ERROR = "server_error"  # the server sent an error frame (detail: its code)

# Connection phases.
_IDLE, _WAITING, _CONNECTING, _HELLO, _READY, _REVOKED, _INVALID = range(7)

_CLASSES = ("read_only", "undoable", "final")


def backoff_delay_ms(failures, rnd):
    """Delay before attempt n+1 after n consecutive failures: random in [cap/2, cap], cap = min(60 s, 2^(n+1) s)."""
    cap = BACKOFF_MAX_MS
    if failures < 5:
        cap = 2000 << failures  # 2, 4, 8, 16, 32 s
    if cap > BACKOFF_MAX_MS:
        cap = BACKOFF_MAX_MS
    low = cap // 2
    if low < BACKOFF_MIN_MS:
        low = BACKOFF_MIN_MS
    return low + rnd % (cap - low + 1)


def valid_name(name):
    """True when name matches ^[a-z][a-z0-9_]{0,62}$ (resource keys, command and event names)."""
    if not isinstance(name, str) or not name or len(name) > 63:
        return False
    if not ("a" <= name[0] <= "z"):
        return False
    for c in name[1:]:
        if not ("a" <= c <= "z" or "0" <= c <= "9" or c == "_"):
            return False
    return True


def random32():
    if _urandom is not None:
        try:
            return int.from_bytes(_urandom(4), "big")
        except Exception:
            pass
    import random

    return random.getrandbits(32)


try:
    json.dumps({}, separators=(",", ":"))

    def dumps(v):
        return json.dumps(v, separators=(",", ":"))

except TypeError:  # older ports without separators

    def dumps(v):
        return json.dumps(v)


def nesting_ok(text, limit=JSON_NESTING_LIMIT):
    """True when JSON text nests at most `limit` levels (a cheap count first, a scan only for bracket-heavy text)."""
    if text.count("{") + text.count("[") <= limit:
        return True
    depth = 0
    in_str = False
    esc = False
    for c in text:
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "{" or c == "[":
            depth += 1
            if depth > limit:
                return False
        elif c == "}" or c == "]":
            depth -= 1
    return True


def _is_awaitable(x):
    # CPython coroutines have __await__; MicroPython coroutines are generators.
    return hasattr(x, "__await__") or (hasattr(x, "send") and hasattr(x, "throw"))


def _schema(value):
    # A schema given as a dict or as a JSON string. Returns (object, error).
    if value is None:
        return None, ""
    if isinstance(value, (str, bytes)):
        try:
            return json.loads(value), ""
        except ValueError:
            return None, "schema is not valid JSON"
    return value, ""


class _Command:
    __slots__ = ("name", "cls", "schema", "schema_err", "description", "handler")


class Resource:
    """One device resource: its commands, events, state and desired state. Made by Edge.device()."""

    def __init__(self, edge, key, name=None):
        self._edge = edge
        self.key = key
        self.name = name
        self._commands = []
        self._events = []  # [name, schema, schema_err, description]
        self._state_schema = None
        self._state_schema_err = ""
        self._answers = [None] * DEDUP_WINDOW  # (id, ack frame) ring
        self._answer_next = 0
        self._on_desired = None
        self._desired = None  # latest desired state not yet applied
        self._desired_pending = False
        self._state = None  # latest reported state (JSON text)
        self._state_pending = False  # not yet sent on the current connection
        self._state_ever_sent = False
        self._state_sent_at = 0

    # -- declarations ----------------------------------------------------------------------------------------------

    def command(self, name, input_schema=None, cls="final", handler=None, description=None):
        """Declare a command. Use as a decorator (@r.command("set_relay", schema, "undoable")) or pass handler=.

        The handler gets the arguments (a dict) and returns the result (a dict, or None for {}); raise to fail (the
        exception text becomes ack.error). It may be a plain function or an async one. cls is "read_only",
        "undoable" or "final" (None means final, the strictest). Schemas are dicts or JSON strings.
        """

        def register(fn):
            c = _Command()
            c.name = name
            c.cls = cls or "final"
            c.schema, c.schema_err = _schema(input_schema)
            c.description = description
            c.handler = fn
            self._commands.append(c)
            self._edge._doc = None
            return fn

        if handler is not None:
            register(handler)
            return self
        return register

    def event(self, name, payload_schema=None, description=None):
        """Declare an event. payload_schema defaults to {"type": "object"}."""
        if payload_schema is None:
            payload_schema = {"type": "object"}
        s, err = _schema(payload_schema)
        self._events.append([name, s, err, description])
        self._edge._doc = None
        return self

    def state(self, state_schema):
        """Declare the state schema (a JSON Schema object)."""
        self._state_schema, self._state_schema_err = _schema(state_schema)
        self._edge._doc = None
        return self

    def on_desired(self, fn):
        """Handle the desired state set in the cloud (a workflow, an agent or the Console). Use as a decorator.

        fn(desired) gets only the keys to set. Return None (or True) when applied: the library then reports the last
        reported state with those keys set. Return a dict to report that as the state instead (the device's own
        reading). Return False when it could not be applied (nothing is reported). It may be async. It runs after
        every welcome and every change, so make it idempotent.
        """
        self._on_desired = fn
        return fn

    # -- events and state ------------------------------------------------------------------------------------------

    def emit_nowait(self, event, payload=None, key=None):
        """Send an event now. Returns False when it was not sent; Edge.last_error says why: not_connected,
        not_accepted, unknown_event, too_large, rate_limited, send_failed."""
        e = self._edge
        if e._phase != _READY:
            return e._fail("not_connected")
        if not e.accepted(self.key):
            return e._fail("not_accepted")
        if not self._has_event(event):
            return e._fail("unknown_event")
        k = key if key else e._make_event_key()
        try:
            frame = dumps(
                {
                    "v": PROTOCOL_VERSION,
                    "type": "event",
                    "resource": self.key,
                    "event": event,
                    "key": k,
                    "payload": {} if payload is None else payload,
                }
            )
        except Exception:
            return e._fail("invalid_payload")
        if len(frame) > MAX_FRAME_BYTES:
            return e._fail("too_large")
        if not e._take_event_token():
            return e._fail("rate_limited")
        if not e._send(frame):
            return e._fail("send_failed")
        return True

    async def emit(self, event, payload=None, key=None):
        """Send an event (see emit_nowait) and let the connection task write it."""
        ok = self.emit_nowait(event, payload, key)
        await _sleep0()
        return ok

    def report(self, state):
        """Report the current state (a dict). The latest is sent at most once a second, and again after every
        reconnect. Returns False when the state is not a dict or is over 64 KB."""
        if not isinstance(state, dict):
            return self._edge._fail("state_not_object")
        try:
            s = dumps(state)
        except Exception:
            return self._edge._fail("invalid_state")
        if len(s) + len(self.key) + 64 > MAX_FRAME_BYTES:
            return self._edge._fail("too_large")
        self._state = s
        self._state_pending = True
        self._edge._flush_states(False)
        return True

    # -- internals -------------------------------------------------------------------------------------------------

    def _find_command(self, name):
        for c in self._commands:
            if c.name == name:
                return c
        return None

    def _has_event(self, name):
        for e in self._events:
            if e[0] == name:
                return True
        return False

    def _find_answer(self, cid):
        for a in self._answers:
            if a is not None and a[0] == cid:
                return a[1]
        return None

    def _store_answer(self, cid, frame):
        self._answers[self._answer_next] = (cid, frame)
        self._answer_next = (self._answer_next + 1) % DEDUP_WINDOW


async def _sleep0():
    import asyncio

    await asyncio.sleep(0)


class Core:
    """The protocol state machine. Edge (edge.py) adds the network; tests drive it with a fake send function."""

    def __init__(self, key, host="router.agentruntime.io", port=443, path="/v1/edge/connect", fw=None):
        self._resources = []
        self._key = key or ""
        self._host = host
        self._port = port
        self._path = path
        self._fw = fw or ("edge-micropython/" + VERSION)
        self._revoked_key = None
        self.last_error = ""
        self.endpoint_id = ""
        self._boot_id = "%08x" % random32()
        self._phase = _IDLE
        self._phase_at = 0
        self._wait_ms = 0
        self._failures = 0
        self._last_rx = 0
        self._close_reason = ""
        self._queue = []  # (command dict, received at)
        self._accepted = {}
        self._pending = {}
        self._tokens = EVENT_BURST * 1000  # milli-tokens
        self._tokens_at = ticks_ms()
        self._event_counter = 0
        self.rechecks_answered = 0
        self._doc = None
        self._tx = None  # send(text) -> bool, set while a connection is open
        self.on_status = None  # fn(status, detail)
        self.log = None  # fn(line)

    # -- public ----------------------------------------------------------------------------------------------------

    def device(self, key, name=None):
        """Declare a device resource (key matches ^[a-z][a-z0-9_]{0,62}$). Declare everything before run()."""
        r = self.find(key)
        if r is None:
            r = Resource(self, key, name)
            self._resources.append(r)
            self._doc = None
        return r

    def find(self, key):
        for r in self._resources:
            if r.key == key:
                return r
        return None

    @property
    def ready(self):
        return self._phase == _READY

    @property
    def stopped(self):
        return self._phase in (_REVOKED, _INVALID)

    @property
    def retry_delay_ms(self):
        return self._wait_ms

    @property
    def failures(self):
        return self._failures

    def accepted(self, resource, command=None):
        """True when the last welcome accepted the resource (and, if given, the command)."""
        v = self._accepted.get(resource)
        if not isinstance(v, list):
            return False
        return command is None or command in v

    def pending(self, resource, command=None):
        """True when the resource (or the command) waits for an admin's approval."""
        v = self._pending.get(resource)
        if not isinstance(v, list):
            return False
        return command is None or command in v

    def set_key(self, key):
        """Change the key (after a rotation). After "revoked", only a different key resumes."""
        key = key or ""
        if key == self._key:
            return
        self._key = key
        if self._phase in (_IDLE, _INVALID):
            return
        self._close_transport()
        self._queue = []
        self._failures = 0
        self._set_phase(_WAITING)
        self._wait_ms = 0

    def capability_document(self):
        """The capability document built from the declarations, as JSON text."""
        if self._doc is not None:
            return self._doc
        resources = []
        for r in self._resources:
            o = {"key": r.key, "resource_type": "device"}
            if r.name:
                o["name"] = r.name
            if r._commands:
                cs = {}
                for c in r._commands:
                    co = {}
                    if c.description:
                        co["description"] = c.description
                    co["class"] = c.cls
                    if c.schema is not None:
                        co["input_schema"] = c.schema
                    cs[c.name] = co
                o["commands"] = cs
            if r._events:
                es = {}
                for name, schema, _err, desc in r._events:
                    eo = {}
                    if desc:
                        eo["description"] = desc
                    if schema is not None:
                        eo["payload_schema"] = schema
                    es[name] = eo
                o["events"] = es
            if r._state_schema is not None:
                o["state_schema"] = r._state_schema
            resources.append(o)
        self._doc = dumps({"resources": resources})
        return self._doc

    def validate(self):
        """Checks the declarations against the platform's rules. Returns "" when valid, else the first problem.

        Schemas are only checked to be JSON objects of at most 16 KB; the server validates them fully (D25).
        """
        if len(self._resources) > MAX_RESOURCES:
            return "at most 32 resources"
        seen = []
        for r in self._resources:
            p = "resource %s: " % r.key
            if not valid_name(r.key):
                return p + "key must match ^[a-z][a-z0-9_]{0,62}$"
            if r.key in seen:
                return p + "declared twice"
            seen.append(r.key)
            if r.name and len(r.name) > 200:
                return p + "name is over 200 characters"
            if len(r._commands) > MAX_COMMANDS:
                return p + "at most 32 commands"
            if len(r._events) > MAX_EVENTS:
                return p + "at most 32 events"
            names = []
            for c in r._commands:
                cp = p + "command %s: " % c.name
                if not valid_name(c.name):
                    return cp + "name must match ^[a-z][a-z0-9_]{0,62}$"
                if c.name in names:
                    return cp + "declared twice"
                names.append(c.name)
                if c.cls not in _CLASSES:
                    return cp + "class must be read_only, undoable or final"
                if c.description and len(c.description) > 1000:
                    return cp + "description is over 1000 characters"
                if not callable(c.handler):
                    return cp + "no handler"
                if c.schema is not None or c.schema_err:
                    e = _check_schema(c.schema, c.schema_err)
                    if e:
                        return cp + "input " + e
            names = []
            for name, schema, err, desc in r._events:
                ep = p + "event %s: " % name
                if not valid_name(name):
                    return ep + "name must match ^[a-z][a-z0-9_]{0,62}$"
                if name in names:
                    return ep + "declared twice"
                names.append(name)
                if desc and len(desc) > 1000:
                    return ep + "description is over 1000 characters"
                e = _check_schema(schema, err)
                if e:
                    return ep + "payload " + e
            if r._state_schema is not None or r._state_schema_err:
                e = _check_schema(r._state_schema, r._state_schema_err)
                if e:
                    return p + "state " + e
        try:
            doc = self.capability_document()
        except Exception:
            return "capability document is not JSON-encodable"
        if len(doc) > MAX_DOCUMENT_BYTES:
            return "capability document is over 128 KB"
        if len(doc) + len(self._fw) + 64 > MAX_FRAME_BYTES:
            return "hello frame would be over 64 KB"
        return ""

    # -- driven by the connection (edge.py) ------------------------------------------------------------------------

    def _begin(self):
        self._tokens = EVENT_BURST * 1000
        self._tokens_at = ticks_ms()
        self._failures = 0
        self._set_phase(_WAITING)  # first attempt at once
        self._wait_ms = 0

    def _start_attempt(self):
        """Validates, then moves to the connecting phase. Returns False when the declarations are invalid."""
        err = self.validate()
        if err:
            self._phase = _INVALID
            self.last_error = err
            self._logf("capabilities invalid: %s", err)
            self._status(INVALID_CAPABILITIES, err)
            return False
        self._set_phase(_CONNECTING)
        self._queue = []
        self._status(CONNECTING)
        return True

    def _on_open(self, tx):
        """The WebSocket is open: send hello."""
        if self._phase != _CONNECTING:
            return False
        self._tx = tx
        self._set_phase(_HELLO)
        self._last_rx = self._phase_at
        self._close_reason = ""
        frame = '{"v":1,"type":"hello","fw":%s,"capabilities":%s}' % (dumps(self._fw), self.capability_document())
        self._status(CONNECTED)
        if not self._send(frame):
            self._drop()
            return False
        return True

    def _on_disconnect(self, http_status=0):
        """The connection ended or was refused (401, 503 or 0)."""
        if self._phase not in (_CONNECTING, _HELLO, _READY):
            return
        self._tx = None
        self._queue = []
        if http_status == 401:
            self.last_error = "unauthorized"
            self._status(UNAUTHORIZED, "401")
        elif http_status == 503:
            self.last_error = "unavailable"
            self._status(UNAVAILABLE, "503")
        else:
            self._status(DISCONNECTED, str(http_status) if http_status else self._close_reason)
        # The key is dead (rotated) or another connection holds it (replaced): no point retrying soon (30-60 s).
        if self._close_reason in ("rotated", "replaced") and self._failures < 5:
            self._failures = 5
        self._close_reason = ""
        self._schedule_retry()

    def _tick(self):
        """Timers: no frame for 90 s, or no welcome 30 s after hello, drops the connection."""
        if self._phase not in (_HELLO, _READY):
            return
        now = ticks_ms()
        if ticks_diff(now, self._last_rx) >= IDLE_TIMEOUT_MS:
            self._logf("no frame from the server for %d ms; reconnecting", ticks_diff(now, self._last_rx))
            self._drop()
        elif self._phase == _HELLO and ticks_diff(now, self._phase_at) >= CONNECT_TIMEOUT_MS:
            self._logf("no welcome; reconnecting")
            self._drop()

    async def _service(self):
        """Runs queued commands, applies desired state and sends due state. Commands run here, not in the reader,
        so handlers may emit events and report state."""
        while self._queue and self._phase in (_HELLO, _READY):
            d, received_at = self._queue.pop(0)
            await self._handle_command(d, received_at)
        await self._apply_desired()
        self._flush_states(False)

    def _on_text(self, text):
        """One text frame from the server."""
        if self._phase not in (_HELLO, _READY):
            return
        now = ticks_ms()
        if len(text) > MAX_FRAME_BYTES:
            self._logf("frame over 64 KB ignored")
            return
        if not nesting_ok(text):
            self._logf("frame nested deeper than 32 levels; ignored")
            return
        try:
            d = json.loads(text)
        except ValueError:
            self._logf("frame is not JSON; ignored")
            return
        if not isinstance(d, dict) or d.get("v") != PROTOCOL_VERSION:
            return
        self._last_rx = now
        t = d.get("type")
        if t == "ping":
            pong = {"v": PROTOCOL_VERSION, "type": "pong"}
            if d.get("id") is not None:
                pong["id"] = d["id"]
            self._send(dumps(pong))
        elif t == "welcome":
            if isinstance(d.get("endpoint_id"), str):
                self.endpoint_id = d["endpoint_id"]
            a, p = d.get("accepted"), d.get("pending")
            self._accepted = a if isinstance(a, dict) else {}
            self._pending = p if isinstance(p, dict) else {}
            first = self._phase == _HELLO
            self._phase = _READY
            self._failures = 0
            if first:
                for r in self._resources:
                    if r._state is not None:
                        r._state_pending = True
            self._status(READY, self.endpoint_id)
            # Commands whose outcome the cloud did not learn: answer each id still remembered with its stored ack.
            rc = d.get("recheck")
            if isinstance(rc, list):
                self._answer_recheck(rc)
        elif t == "desired":
            r = self.find(d.get("resource"))
            st = d.get("state")
            if r is None or not isinstance(st, dict):
                self._logf("desired frame for an unknown resource or without a state object; ignored")
                return
            r._desired = st
            r._desired_pending = True  # applied by _service(); the latest one wins
        elif t == "command":
            if len(self._queue) >= MAX_QUEUED_COMMANDS:
                cid = d.get("id")
                if isinstance(cid, str) and cid:
                    self._send(dumps({"v": 1, "type": "ack", "id": cid, "status": "failed", "error": "busy"}))
                return
            self._queue.append((d, now))
        elif t == "error":
            code = d.get("code")
            code = code if isinstance(code, str) else ""
            self._logf("server error %s: %s", code or "?", d.get("message") or "")
            self._status(SERVER_ERROR, code)
        elif t == "close":
            reason = d.get("reason")
            self._close_reason = reason if isinstance(reason, str) else ""
            self._logf("server closed the connection: %s", self._close_reason)
            if self._close_reason == "revoked":
                self._close_transport()
                self._tx = None
                self._queue = []
                self._phase = _REVOKED
                self._revoked_key = self._key
                self.last_error = "revoked"
                self._status(REVOKED)
            else:
                self._drop()
        # Unknown types are ignored, so newer servers can add frames.

    # -- internals -------------------------------------------------------------------------------------------------

    async def _handle_command(self, d, received_at):
        cid = d.get("id")
        if not isinstance(cid, str) or not cid:
            return  # cannot answer without an id
        a = {"v": PROTOCOL_VERSION, "type": "ack", "id": cid}
        r = self.find(d.get("resource"))
        if r is None:
            a["status"] = "failed"
            a["error"] = "unknown_resource"
            self._send(dumps(a))
            return
        stored = r._find_answer(cid)
        if stored is not None:
            self._send(stored)  # a repeated id gets the first answer; the command does not run again
            return
        ttl = d.get("ttl_ms")
        expired = False
        if isinstance(ttl, (int, float)) and not isinstance(ttl, bool):
            expired = ticks_diff(ticks_ms(), received_at) >= ttl
        c = r._find_command(d.get("command"))
        args = d.get("args")
        if expired:
            a["status"] = "failed"
            a["error"] = "expired"
        elif c is None:
            a["status"] = "failed"
            a["error"] = "unknown_command"
        elif args is not None and not isinstance(args, dict):
            a["status"] = "failed"
            a["error"] = "invalid_args"
        else:
            try:
                res = c.handler(args if args is not None else {})
                if _is_awaitable(res):
                    res = await res
                if res is None:
                    res = {}
                elif not isinstance(res, dict):
                    res = {"value": res}
                a["status"] = "done"
                a["result"] = res
            except Exception as e:
                a["status"] = "failed"
                a["error"] = str(e) or "failed"
        try:
            frame = dumps(a)
        except Exception:
            a.pop("result", None)
            a["status"] = "failed"
            a["error"] = "failed"
            self._logf("result of %s is not JSON-encodable", d.get("command"))
            frame = dumps(a)
        if len(frame) > MAX_FRAME_BYTES:
            a.pop("result", None)
            a["status"] = "failed"
            a["error"] = "result_too_large"
            frame = dumps(a)
        r._store_answer(cid, frame)
        self._send(frame)

    def _answer_recheck(self, ids):
        for cid in ids:
            if not isinstance(cid, str) or not cid:
                continue
            for r in self._resources:
                stored = r._find_answer(cid)
                if stored is not None:
                    if self._send(stored):
                        self.rechecks_answered += 1
                    break

    async def _apply_desired(self):
        if self._phase != _READY:
            return
        for r in self._resources:
            if not r._desired_pending:
                continue
            r._desired_pending = False
            desired = r._desired
            if r._on_desired is None:
                self._logf("desired state for %s but no on_desired handler; ignored", r.key)
                continue
            try:
                res = r._on_desired(dict(desired))
                if _is_awaitable(res):
                    res = await res
            except Exception as e:
                self._logf("desired state for %s failed: %s", r.key, e)
                res = False
            if isinstance(res, dict) and res:
                r.report(res)
            elif res is False:
                self._logf("desired state for %s was not applied", r.key)
            else:
                # Apply-then-report: the last reported state with the desired keys set.
                merged = {}
                if r._state:
                    try:
                        merged = json.loads(r._state)
                    except ValueError:
                        merged = {}
                for k in desired:
                    merged[k] = desired[k]
                r.report(merged)

    def _flush_states(self, force):
        if self._phase != _READY:
            return
        now = ticks_ms()
        for r in self._resources:
            if not r._state_pending or r._state is None or not self.accepted(r.key):
                continue
            if not force and r._state_ever_sent and ticks_diff(now, r._state_sent_at) < STATE_INTERVAL_MS:
                continue
            frame = '{"v":1,"type":"state","resource":%s,"state":%s}' % (dumps(r.key), r._state)
            if self._send(frame):
                r._state_pending = False
                r._state_ever_sent = True
                r._state_sent_at = now

    def _event_tokens(self):
        now = ticks_ms()
        elapsed = ticks_diff(now, self._tokens_at)
        if elapsed > 10000:
            elapsed = 10000
        if elapsed < 0:
            elapsed = 0
        self._tokens_at = now
        self._tokens += elapsed * EVENT_RATE_PER_SECOND  # milli-tokens: 10 tokens/s = 10 milli-tokens/ms
        if self._tokens > EVENT_BURST * 1000:
            self._tokens = EVENT_BURST * 1000
        return self._tokens // 1000

    def _take_event_token(self):
        self._event_tokens()
        if self._tokens < 1000:
            return False
        self._tokens -= 1000
        return True

    def _make_event_key(self):
        self._event_counter += 1
        return "%s-%d" % (self._boot_id, self._event_counter)

    def _schedule_retry(self):
        self._wait_ms = backoff_delay_ms(self._failures, random32())
        if self._failures < 250:
            self._failures += 1
        self._set_phase(_WAITING)
        self._logf("reconnecting in %d ms", self._wait_ms)

    def _drop(self):
        self._close_transport()
        self._on_disconnect(0)

    def _close_transport(self):
        # Overridden by Edge to close the socket.
        self._tx = None

    def _send(self, frame):
        if len(frame) > MAX_FRAME_BYTES:
            return False
        if self._phase not in (_HELLO, _READY) or self._tx is None:
            return False
        try:
            return self._tx(frame) is not False
        except Exception as e:
            self._logf("send failed: %s", e)
            return False

    def _set_phase(self, phase):
        self._phase = phase
        self._phase_at = ticks_ms()

    def _fail(self, err):
        self.last_error = err
        return False

    def _status(self, s, detail=""):
        if self.on_status is not None:
            try:
                self.on_status(s, detail or "")
            except Exception as e:
                self._logf("on_status raised %s", e)

    def _logf(self, fmt, *args):
        if self.log is not None:
            try:
                self.log(fmt % args if args else fmt)
            except Exception:
                pass


def _check_schema(schema, err):
    if err:
        return err
    if not isinstance(schema, dict):
        return "schema must be a JSON object"
    try:
        n = len(dumps(schema))
    except Exception:
        return "schema is not JSON-encodable"
    if n > MAX_SCHEMA_BYTES:
        return "schema is over 16 KB"
    return ""
