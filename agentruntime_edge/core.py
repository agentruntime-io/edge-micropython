# AgentRuntime Edge for MicroPython - protocol core.
# SPDX-License-Identifier: MIT
#
# Board-independent implementation of the Edge device protocol (version 2), a port of the Arduino library's core
# (edge-arduino, src/edge/EdgeClient.cpp) with the same constants and behaviour: capability document with delivery
# and durability declarations (or a device profile), hello/welcome with the session epoch and generation, the
# device-driven heartbeat, commands (epoch check,
# admission deadline, dedupe, replay protection, latest-wins, the persistent journal with stages and recorded
# results), reconciliation (recheck batches and journal_ack), the acknowledged event outbox (event ids, emit()
# outcomes, RAM and flash records, drop reports, replay within rate limits and a window), plain and history state,
# desired state, storage health, close handling with the reconnect hint, and reconnect with exponential backoff and
# jitter. It does no network I/O itself: edge.py drives it over a WebSocket. Frames go through a codec object: the
# compact binary codec (codec_compact.py, the default) or JSON text (codec_json.py); the core works on v2 frames
# (dicts, or JSON text it builds) either way. It runs on MicroPython and on CPython (for unit tests). See the Edge
# reliability spec (sections 2-9) and the compact protocol spec (sections 3-5) for the rules.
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

from . import outbox as _ob
from .outbox import R_KIND, R_RES, R_T, R_SENT, R_W

# journal.py, store.py (FileStore), outbox_store.py and the codec modules are imported on first use.

VERSION = "0.2.0"

# Protocol constants. They match the Arduino core (EdgeProtocol::k*) and PORTING.md; ports must keep these values.
PROTOCOL_VERSION = 2
MAX_FRAME_BYTES = 64 * 1024  # per frame, both directions
MAX_DOCUMENT_BYTES = 128 * 1024  # capability document
MAX_SCHEMA_BYTES = 16 * 1024  # each JSON Schema
MAX_RESOURCES = 32
MAX_COMMANDS = 32  # per resource
MAX_EVENTS = 32  # per resource
JSON_NESTING_LIMIT = 32
DEDUP_WINDOW = 32  # volatile command ids remembered per resource
EVENT_RATE_PER_SECOND = 10  # live records; welcome.limits may change these
EVENT_BURST = 50
REPLAY_PER_SECOND = 20  # records emitted before the connection's welcome
REPLAY_BURST = 50
EVENT_WINDOW = 8  # unacked records in flight
RESEND_MS = 30000  # an unacked record with no answer is sent again
SEND_MARGIN = 500  # milli-tokens kept back when sending records: the platform counts by arrival time, so a record
                   # sent exactly at the limit could arrive "early" after network or scheduling jitter
STATE_INTERVAL_MS = 1000  # per resource
BACKOFF_MIN_MS = 1000
BACKOFF_MAX_MS = 60000
RETRY_AFTER_MAX_MS = 60000  # longest wait taken from a 503's Retry-After
HEARTBEAT_DEFAULT_S = 120  # H when neither the welcome nor the application says (the router applies 30-240)
HEARTBEAT_GRACE_MS = 30000  # nothing received for H + 30 s: the connection is dead
CONNECT_TIMEOUT_MS = 30000  # handshake not finished; also no welcome after hello
MAX_RX_BYTES = 4096  # hello.max_rx with the compact codec: the largest frame body this device accepts
REFUSAL_MIN_MS = 150000  # a refused profile is retried after 2.5-5 minutes (spec 2.6)
REFUSAL_MAX_MS = 300000
MAX_QUEUED_COMMANDS = 16
MAX_UNSENT_ACKS = 16  # acks of commands that finished while disconnected, sent after the next welcome
RECEIVE_CAP_BYTES = 16 * 1024  # default largest incoming WebSocket message on MicroPython (D24)
JOURNAL_SLOTS = 16  # file store default; 4-64
OUTBOX_RAM_RECORDS = 32
OUTBOX_RAM_BYTES = 8 * 1024
OUTBOX_PERSISTENT_RECORDS = 64
WRITE_BUDGET_PER_HOUR = 1200  # flash writes (file store); journal-tracked command = 2, persistent record = 2
WRITE_BUDGET_BURST = 60
HEALTH_INTERVAL_MS = 300000  # health frames at most every 5 minutes...
HEALTH_CHANGE_MS = 10000  # ...and soon (10 s apart at most) when the degraded list changes
STORE_RECOVER_MS = 60000  # the store counts as failed for 60 s after a failed write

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

# emit() outcomes (section 5.2); ok(outcome) is true for the first two.
PERSISTED = _ob.PERSISTED
BUFFERED_VOLATILE = _ob.BUFFERED_VOLATILE
REJECTED_CAPACITY = _ob.REJECTED_CAPACITY
REJECTED_BUDGET = _ob.REJECTED_BUDGET
REJECTED_SIZE = _ob.REJECTED_SIZE
STORAGE_FAILED = _ob.STORAGE_FAILED
REJECTED_RATE = _ob.REJECTED_RATE
NOT_ACCEPTED = _ob.NOT_ACCEPTED
ok = _ob.ok

# Connection phases.
_IDLE, _WAITING, _CONNECTING, _HELLO, _READY, _REVOKED, _INVALID = range(7)

_CLASSES = ("read_only", "undoable", "final")
_PRESETS = ("online_only", "queue_until_expiry", "desired_state", "confirmed")
_CLASS_PRESET = {"read_only": "online_only", "undoable": "queue_until_expiry", "final": "confirmed"}
_TRANSIENT_RECORD_ERRORS = ("rate_limited", "slow_down", "unavailable", "not_ready")
_PROFILE_REFUSALS = ("unknown_profile", "profile_mismatch", "profile_not_allowed")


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


def unix_ms():
    """Unix time in ms when the board's clock is set (year 2025 or later), else None."""
    import time

    try:
        if time.gmtime()[0] < 2025:
            return None
        off = 0 if time.gmtime(0)[0] == 1970 else 946684800000  # ports with the 2000 epoch
        try:
            return time.time_ns() // 1000000 + off
        except AttributeError:
            return int(time.time() * 1000) + off
    except Exception:
        return None


def _is_awaitable(x):
    # CPython coroutines have __await__; MicroPython coroutines are generators.
    return hasattr(x, "__await__") or (hasattr(x, "send") and hasattr(x, "throw"))


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _missing(schema, args):
    # True when the input schema lists a required field that args (a dict) does not have.
    req = schema.get("required") if isinstance(schema, dict) else None
    if not isinstance(req, list) or not isinstance(args, dict):
        return False
    for k in req:
        if k not in args:
            return True
    return False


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


class MemoryStore:
    """Records in RAM. Not persistent: no journal and no persistent outbox (journal-tracked commands are
    unavailable on the platform side, persistent events need fallback="ram")."""

    persistent = False

    def __init__(self):
        self._d = {}

    def open(self):
        return True

    def read(self, name):
        return self._d.get(name)

    def write(self, name, text):
        self._d[name] = text
        return True

    def remove(self, name):
        self._d.pop(name, None)
        return True

    def names(self):
        return list(self._d)

    def wipe(self):
        self._d = {}
        return True


class Bucket:
    """A token bucket counted in milli-tokens: `rate` tokens per `per_ms`, at most `burst`."""

    __slots__ = ("rate", "per_ms", "burst", "units", "at")

    def __init__(self, rate, burst, per_ms=1000):
        self.rate = rate
        self.per_ms = per_ms
        self.burst = burst
        self.units = burst * per_ms  # one token = per_ms units; refill = rate units per ms
        self.at = ticks_ms()

    def _refill(self):
        now = ticks_ms()
        el = ticks_diff(now, self.at)
        self.at = now
        if el > 0:
            cap = self.burst * self.per_ms
            self.units = cap if el >= cap // self.rate else min(cap, self.units + el * self.rate)

    def left(self):
        self._refill()
        return self.units // self.per_ms

    def take(self, n=1, margin=0):
        """Takes n tokens when n + margin (in milli-tokens / 1000) are there."""
        self._refill()
        if self.units < n * self.per_ms + margin * self.per_ms // 1000:
            return False
        self.units -= n * self.per_ms
        return True

    def wait_ms(self, n=1):
        self._refill()
        short = n * self.per_ms - self.units
        return 0 if short <= 0 else (short + self.rate - 1) // self.rate


class _Command:
    __slots__ = ("name", "cls", "schema", "schema_err", "description", "handler", "delivery", "max_queue_s",
                 "tracking", "retry", "max_trigger_age_s")


class _Event:
    __slots__ = ("name", "schema", "schema_err", "description", "durability", "fallback", "overflow", "max_age_s")


class Resource:
    """One device resource: its commands, events, state and desired state. Made by Edge.device()."""

    def __init__(self, edge, key, name=None):
        self._edge = edge
        self.key = key
        self.name = name
        self._commands = []
        self._events = []
        self._state_schema = None
        self._state_schema_err = ""
        self._history = None  # state_history: None (off), "off", "ram" or "persistent"
        self._answers = [None] * DEDUP_WINDOW  # (id, ack frame) ring
        self._answer_next = 0
        self._on_desired = None
        self._desired = None  # latest desired state not yet applied
        self._desired_pending = False
        self._state = None  # latest reported state (JSON text)
        self._state_at = 0  # when it was reported
        self._state_pending = False  # not yet sent on the current connection
        self._state_ever_sent = False
        self._state_sent_at = 0

    # -- declarations ----------------------------------------------------------------------------------------------

    def command(self, name, input_schema=None, cls="final", handler=None, description=None, delivery=None,
                max_queue_s=None, tracking=None, retry=None, max_trigger_age_s=None):
        """Declare a command. Use as a decorator (@r.command("set_relay", schema, "undoable")) or pass handler=.

        The handler gets the arguments (a dict) and returns the result (a dict, or None for {}); raise to fail (the
        exception text becomes ack.error). It may be a plain function or an async one. cls is "read_only",
        "undoable" or "final" (None means final, the strictest). Schemas are dicts or JSON strings.

        Delivery (optional; the platform's default follows the class): delivery is "online_only",
        "queue_until_expiry", "desired_state" or "confirmed"; max_queue_s 0-86400 (0 or None with online_only);
        tracking="journal" and retry="never" make a preset stricter; max_trigger_age_s 1-86400.
        """

        def register(fn):
            c = _Command()
            c.name = name
            c.cls = cls or "final"
            c.schema, c.schema_err = _schema(input_schema)
            c.description = description
            c.handler = fn
            c.delivery = delivery
            c.max_queue_s = max_queue_s
            c.tracking = tracking
            c.retry = retry
            c.max_trigger_age_s = max_trigger_age_s
            self._commands.append(c)
            self._edge._changed()
            return fn

        if handler is not None:
            register(handler)
            return self
        return register

    def event(self, name, payload_schema=None, description=None, durability=None, fallback=None, overflow=None,
              max_age_s=None):
        """Declare an event. payload_schema defaults to {"type": "object"}.

        durability "ram" (default: kept in RAM until the platform acks it) or "persistent" (written to flash before
        emit() returns "persisted"); fallback "ram" lets a persistent event be kept in RAM when it cannot be written;
        overflow "drop_oldest" (default) or "drop_newest" when the outbox is full; max_age_s 1-604800 drops it unsent
        when older.
        """
        if payload_schema is None:
            payload_schema = {"type": "object"}
        e = _Event()
        e.name = name
        e.schema, e.schema_err = _schema(payload_schema)
        e.description = description
        e.durability = durability
        e.fallback = fallback
        e.overflow = overflow
        e.max_age_s = max_age_s
        self._events.append(e)
        self._edge._changed()
        return self

    def state(self, state_schema, history=None):
        """Declare the state schema (a JSON Schema object). history "ram" or "persistent" (state_history) sends every
        changed report() as a history record through the outbox, so changes made while offline all arrive; the
        default ("off") reports only the latest state."""
        self._state_schema, self._state_schema_err = _schema(state_schema)
        self._history = history
        self._edge._changed()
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
        """Keep an event in the outbox and send it when the connection allows. Returns the outcome (a string):
        "persisted" or "buffered_volatile" when kept (ok(outcome) is true), else "rejected_capacity",
        "rejected_budget", "rejected_size", "storage_failed", "rejected_rate" or "not_accepted". key is an optional
        business idempotency key (at most 256 bytes)."""
        e = self._edge
        ev = self._find_event(event)
        if ev is None or (e._welcomed and not e.accepted(self.key)):
            return e._outcome(NOT_ACCEPTED)
        try:
            rest = '"resource":%s,"event":%s,"payload":%s' % (dumps(self.key), dumps(event),
                                                              "{}" if payload is None else dumps(payload))
            if key:
                rest += ',"key":%s' % dumps(str(key)[:256])
        except Exception:
            e.last_error = "invalid_payload"
            return NOT_ACCEPTED
        if e._check("e", self.key, event, payload):
            e.last_error = "invalid_payload"
            return NOT_ACCEPTED
        persistent = ev.durability == "persistent"
        if persistent:
            ts = unix_ms()
            if ts is not None:
                rest += ',"ts":%d' % ts
        return e._keep("e", self.key, event, rest, persistent, ev.fallback, ev.overflow, ev.max_age_s)

    async def emit(self, event, payload=None, key=None):
        """Like emit_nowait, then lets the connection task write it."""
        out = self.emit_nowait(event, payload, key)
        await _sleep0()
        return out

    def report(self, state):
        """Report the current state (a dict). Plain state: the latest is sent at most once a second, and again after
        every reconnect. With history, every changed state becomes a history record. Returns False when it was not
        kept (Edge.last_error says why)."""
        e = self._edge
        if not isinstance(state, dict):
            return e._fail("state_not_object")
        try:
            s = dumps(state)
        except Exception:
            return e._fail("invalid_state")
        if e._check("s", self.key, None, state):
            return e._fail("invalid_state")
        if len(s) + len(self.key) + 96 > MAX_FRAME_BYTES:
            return e._fail("too_large")
        now = ticks_ms()
        if self._history in ("ram", "persistent"):
            if s == self._state:
                return True  # unchanged: nothing to record
            rest = '"resource":%s,"history":true,"state":%s' % (dumps(self.key), s)
            if self._history == "persistent":
                ts = unix_ms()
                if ts is not None:
                    rest += ',"ts":%d' % ts
            out = e._keep("s", self.key, None, rest, self._history == "persistent", None, "drop_oldest", None)
            if not ok(out):
                return False
            self._state = s
            self._state_at = now
            return True
        self._state = s
        self._state_at = now
        self._state_pending = True
        e._flush_states(False)
        return True

    # -- internals -------------------------------------------------------------------------------------------------

    def _find_command(self, name):
        for c in self._commands:
            if c.name == name:
                return c
        return None

    def _find_event(self, name):
        for e in self._events:
            if e.name == name:
                return e
        return None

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
    """The protocol state machine. Edge (edge.py) adds the network; tests drive it with a fake send function.

    store: a FileStore (or its directory path) keeps the journal and persistent records; MemoryStore (or None) keeps
    nothing across restarts, so the board announces no journal (journal-tracked commands are then unavailable unless
    an admin accepts a weaker guarantee) and persistent events need fallback="ram".

    codec: "compact" (binary frames, the default) or "json" (text frames). profile=(number, version, hash) announces a
    published device profile instead of the capability document; table is its wire table (a dict: "mode": "profile",
    "resources" with numbered commands, events and typed fields), which names the numbers for the handlers.
    heartbeat_s asks the router for the heartbeat (0: its default, 120 s; it applies 30-240); max_rx is the largest
    frame body the board accepts (4096 with the compact codec, max_frame with JSON).
    """

    def __init__(self, key, host="router.agentruntime.io", port=443, path="/v1/edge/connect", fw=None, store=None,
                 journal_slots=JOURNAL_SLOTS, outbox_ram=OUTBOX_RAM_RECORDS, outbox_ram_bytes=OUTBOX_RAM_BYTES,
                 outbox_persistent=OUTBOX_PERSISTENT_RECORDS, codec="compact", profile=None, table=None,
                 heartbeat_s=0, max_rx=None):
        if codec == "compact":
            from .codec_compact import Compact

            self._codec = Compact()
        elif codec == "json":
            from .codec_json import JSON

            self._codec = JSON()
        else:
            raise ValueError('codec must be "compact" or "json"')
        self._profile_arg = profile
        self._profile = None
        if profile is not None:
            from .profile import profile_ref

            self._profile = profile_ref(profile)
        self._table = table
        self._heartbeat_s = heartbeat_s or 0
        self._max_rx = max_rx if max_rx else (MAX_RX_BYTES if codec == "compact" else RECEIVE_CAP_BYTES)
        self._hb_ms = (self._heartbeat_s or HEARTBEAT_DEFAULT_S) * 1000  # the applied heartbeat, from the welcome
        self._pinged = False  # a ping went out in the current silence
        self._refusal = ""  # the profile refusal of this attempt (unknown_profile, profile_mismatch, ...)
        self._resources = []
        self._key = key or ""
        self._host = host
        self._port = port
        self._path = path
        self._fw = fw or ("edge-micropython/" + VERSION)
        self._revoked_key = None
        self.last_error = ""
        self.endpoint_id = ""
        if isinstance(store, str):
            from .store import FileStore

            store = FileStore(store)
        self._store = store if store is not None else MemoryStore()
        self._journal_slots = min(64, max(4, journal_slots))
        self._outbox_cfg = (outbox_ram, outbox_ram_bytes, outbox_persistent)
        self._opened = False
        self._journal = None
        self._outbox = None
        self._budget = Bucket(WRITE_BUDGET_PER_HOUR, WRITE_BUDGET_BURST, 3600000)
        self._store_dead = False  # the store could not be opened this boot
        self._fail_at = None  # when a journal or counter write last failed (unhealthy for 60 s after it)
        self._write_failures = 0
        self._gen = 0  # the generation ids use (control's, from welcome)
        self._boot = 0
        self._hseq = 0
        self._sseq = 0
        self._started_at = ticks_ms()
        self._phase = _IDLE
        self._phase_at = 0
        self._wait_ms = 0
        self._failures = 0
        self._last_rx = 0
        self._close_reason = ""
        self._hint_ms = None  # close server_shutdown: reconnect after exactly this long
        self._queue = []  # (command dict, received at, received after this connection's welcome)
        self._conn_welcomed = False  # the current connection has had its welcome
        self._accepted = {}
        self._pending = {}
        self._unavailable = {}
        self._welcomed = False  # a welcome arrived since run() started
        self._welcomes = 0  # welcomes so far: records made before the current one are replayed
        self._epoch = None  # the epoch of the latest welcome; kept across a drop until the next welcome
        self._seq_seen = 0  # highest command seq seen this boot
        self._latest = {}  # "resource/command" -> highest admitted seq (latest-wins)
        self._running = None  # id of the command whose handler is running
        # Journal-tracked commands that finished this boot but whose outcome write failed: id -> their ack frame
        # (recorded: false). Their journal entry stays "x"; duplicates and rechecks are answered from here (4.4).
        self._unrecorded = {}
        self._unsent = []  # acks to send after the next welcome
        self._verdicts = []  # (id, seq) of interrupted records resolved this boot, sent after the next welcome
        self._live = Bucket(EVENT_RATE_PER_SECOND, EVENT_BURST)
        self._replay = Bucket(REPLAY_PER_SECOND, REPLAY_BURST)
        self._window = EVENT_WINDOW
        self._out_pause = None  # (since, ms): a transient refusal pauses sending
        self._expired_at = 0
        self._health_at = None
        self._health_text = None
        self._health_deg = None
        self.rechecks_answered = 0
        self._doc = None
        self._tx = None  # send(text) -> bool, set while a connection is open
        self._on_interrupted = None
        self.on_status = None  # fn(status, detail)
        self.log = None  # fn(line)
        # Fault injection in tests (spec 12.1, boundaries 3-7): fn(point, command frame) -> True to drop the connection
        # there (the command goes on); to crash, the hook ends the process itself.
        self.test_fault = None

    # -- public ----------------------------------------------------------------------------------------------------

    def device(self, key, name=None):
        """Declare a device resource (key matches ^[a-z][a-z0-9_]{0,62}$). Declare everything before run()."""
        r = self.find(key)
        if r is None:
            r = Resource(self, key, name)
            self._resources.append(r)
            self._changed()
        return r

    def find(self, key):
        for r in self._resources:
            if r.key == key:
                return r
        return None

    def on_interrupted(self, fn):
        """Resolve commands interrupted by a restart (journal-tracked commands that were executing). Use as a
        decorator. fn(info) runs once per interrupted command after each start; info has "id", "seq", "resource" and
        "command" (None when unknown). Return a dict (or True) when it ran (done, with that result), False or raise
        when it did not or failed (failed), or None when it cannot tell (it stays interrupted). It may be async."""
        self._on_interrupted = fn
        return fn

    def wipe_store(self):
        """Factory reset: erases the journal, the persistent event records and the boot counter. Call it while the
        client is stopped (before run()). The next run() starts a new journal, so the platform gives the endpoint a
        new generation: commands it was unsure about read "forgotten". True when the store is empty afterwards."""
        st = self._store
        done = st.wipe() if st.persistent else True
        self._opened = False
        self._journal = None
        self._outbox = None
        self._latest = {}
        self._unrecorded = {}
        self._hseq = 0
        self._gen = 0
        self._fail_at = None
        self._store_dead = False
        return done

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

    @property
    def generation(self):
        return self._gen

    @property
    def boot(self):
        return self._boot

    @property
    def epoch(self):
        return self._epoch

    @property
    def codec(self):
        """"compact" or "json"."""
        return "compact" if self._codec.binary else "json"

    @property
    def heartbeat_s(self):
        """The heartbeat in use: the welcome's (applied by the router), else the requested one, else 120."""
        return self._hb_ms // 1000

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

    def unavailable(self, resource, command):
        """Why the platform cannot run the command now (for example "journal_required"), or None."""
        v = self._unavailable.get(resource)
        if isinstance(v, dict):
            return v.get(command)
        if isinstance(v, list) and command in v:
            return "unavailable"
        return None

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
        """The capability document built from the declarations, as JSON text. Resources, commands and events are
        written in declaration order: the compact codec's dynamic numbering follows that order (spec 2.5), and
        MicroPython dicts do not keep insertion order, so the text is put together here."""
        if self._doc is not None:
            return self._doc
        resources = []
        for r in self._resources:
            o = '{"key":%s,"resource_type":"device"' % dumps(r.key)
            if r.name:
                o += ',"name":' + dumps(r.name)
            if r._commands:
                cs = []
                for c in r._commands:
                    co = {}
                    if c.description:
                        co["description"] = c.description
                    co["class"] = c.cls
                    if c.schema is not None:
                        co["input_schema"] = c.schema
                    for k in ("delivery", "max_queue_s", "tracking", "retry", "max_trigger_age_s"):
                        v = getattr(c, k)
                        if v is not None:
                            co[k] = v
                    cs.append(dumps(c.name) + ":" + dumps(co))
                o += ',"commands":{' + ",".join(cs) + "}"
            if r._events:
                es = []
                for e in r._events:
                    eo = {}
                    if e.description:
                        eo["description"] = e.description
                    if e.schema is not None:
                        eo["payload_schema"] = e.schema
                    for k in ("durability", "fallback", "overflow", "max_age_s"):
                        v = getattr(e, k)
                        if v is not None:
                            eo[k] = v
                    es.append(dumps(e.name) + ":" + dumps(eo))
                o += ',"events":{' + ",".join(es) + "}"
            if r._state_schema is not None:
                o += ',"state_schema":' + dumps(r._state_schema)
            if r._history is not None:
                o += ',"state_history":' + dumps(r._history)
            resources.append(o + "}")
        self._doc = '{"resources":[' + ",".join(resources) + "]}"
        return self._doc

    def _wire_table(self):
        """The session's numbering: the profile's table, or numbers from declaration order (dynamic mode)."""
        if self._profile is not None:
            return self._table
        return self._resources  # the compact codec reads key, _commands and _events (names) in declaration order

    def _changed(self):
        # A declaration changed: the document (and a profile's numbering) are made again when next needed.
        self._doc = None
        if self._profile is not None:
            self._ptable = None

    def _wire(self, force=False):
        # The compact codec numbers with the declarations themselves (dynamic) or with _ptable (a profile).
        if self._codec.binary and self._profile is not None and (force or getattr(self, "_ptable", None) is None):
            from .codec_typed import profile_table

            self._ptable = profile_table(self._table)

    def _check(self, kind, res, name, value):
        """"" when a result ("r"), payload ("e") or state ("s") fits the profile's types (always in dynamic mode
        and with JSON), else why not."""
        if not self._codec.binary or self._profile is None:
            return ""  # dynamic mode: any JSON value goes (it has been encoded once already)
        try:
            self._wire()
        except Exception as e:
            return str(e) or "no wire table"
        from .codec_typed import check

        return check(self, kind, res, name, value)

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
                e = _check_delivery(c)
                if e:
                    return cp + e
                if c.schema is not None or c.schema_err:
                    e = _check_schema(c.schema, c.schema_err)
                    if e:
                        return cp + "input " + e
            names = []
            for ev in r._events:
                ep = p + "event %s: " % ev.name
                if not valid_name(ev.name):
                    return ep + "name must match ^[a-z][a-z0-9_]{0,62}$"
                if ev.name in names:
                    return ep + "declared twice"
                names.append(ev.name)
                if ev.description and len(ev.description) > 1000:
                    return ep + "description is over 1000 characters"
                e = _check_event(ev)
                if e:
                    return ep + e
                e = _check_schema(ev.schema, ev.schema_err)
                if e:
                    return ep + "payload " + e
            if r._history not in (None, "off", "ram", "persistent"):
                return p + "state history must be off, ram or persistent"
            if r._state_schema is not None or r._state_schema_err:
                e = _check_schema(r._state_schema, r._state_schema_err)
                if e:
                    return p + "state " + e
        if self._profile_arg is not None:
            from .profile import check_profile

            return check_profile(self)
        try:
            doc = self.capability_document()
        except Exception:
            return "capability document is not JSON-encodable"
        if len(doc) > MAX_DOCUMENT_BYTES:
            return "capability document is over 128 KB"
        if len(doc) + len(self._fw) + 1024 > MAX_FRAME_BYTES:
            return "hello frame would be over 64 KB"
        return ""

    def storage_health(self):
        """The storage block of hello and of health frames (section 5.7), as a dict."""
        self._open()
        j, ob = self._journal, self._outbox
        h = {"persistent": j is not None}
        deg = []
        if j is not None:
            free, blocked = j.counts()
            h["journal"] = {"slots": j.n, "free": free, "blocked": blocked, "evicted_unretired": j.evicted_unretired}
            if j.pick() < 0:
                deg.append("journal_full")
        h["outbox"] = {"ram": [ob.n_ram, ob.ram_n], "persistent": [ob.n_pers, ob.pers_n]}
        if j is not None or ob.pers_n:
            left = self._budget.left()
            h["budget"] = {"left": left, "per_hour": WRITE_BUDGET_PER_HOUR}
            if left < 2:
                deg.append("budget_exhausted")
            elif left * 10 < WRITE_BUDGET_BURST:
                deg.append("budget_low")
        now = ticks_ms()
        age = ob.oldest_age_ms(now, ticks_diff(now, self._started_at))
        if age is not None:
            h["oldest_undelivered_s"] = age // 1000
        h["dropped_total"] = ob.dropped_total
        h["fallbacks_total"] = ob.fallbacks_total
        h["write_failures"] = self._write_failures + ob.write_failures
        if self._unhealthy():
            deg.append("storage_failed")
        if ob.n_ram >= ob.ram_n or (ob.pers_n and ob.n_pers >= ob.pers_n):
            deg.append("outbox_full")
        h["degraded"] = deg
        return h

    # -- storage ---------------------------------------------------------------------------------------------------

    def _open(self):
        """Opens the store once per run: boot counter, journal and the persistent outbox records."""
        if self._opened:
            return
        self._opened = True
        self._started_at = ticks_ms()
        st = self._store
        ram_n, ram_b, pers_n = self._outbox_cfg
        if st.persistent:
            usable = st.open()
            boot = None
            if usable:
                from .journal import Journal

                j = Journal(st, self._journal_slots)
                if j.load(random32()):
                    try:
                        boot = int(st.read("boot") or "0") + 1
                    except ValueError:
                        boot = 1
                    if boot > 0xFFFFFFFF:
                        boot = 1
                    if not st.write("boot", str(boot)):
                        boot = None
                if boot is not None:
                    self._journal = j
                    self._boot = boot
                    self._gen = j.gen
                    for k, seq in j.latest():
                        if seq > self._latest.get(k, 0):
                            self._latest[k] = seq
            if boot is None:  # the store cannot be used this boot: behave like a board without one
                self._logf("storage failed; no journal and no persistent outbox this boot")
                self._store_dead = True
                self._write_failures += 1
                self._store = st = MemoryStore()
        if self._journal is None:
            self._boot = (random32() & 0x7FFFFFFF) or 1
        self._outbox = _ob.Outbox(st, self._new_id, self._budget, ram_n, ram_b, pers_n, self._undo_id)
        self._outbox.boot = self._boot
        if st.persistent:
            self._outbox.load()

    def _new_id(self):
        self._hseq += 1
        return self._gen, self._boot, self._hseq

    def _undo_id(self, h):
        if h == self._hseq:
            self._hseq -= 1

    def _keep(self, kind, res, ev, rest, persistent, fallback, overflow, max_age):
        self._open()
        out = self._outbox.add(kind, res, ev, rest, persistent, fallback, overflow or "drop_oldest", max_age,
                               self._phase == _READY, self._live.left() > 0, ticks_ms(), self._welcomes)
        if ok(out):
            self._pump()
        else:
            self.last_error = out
        return out

    def _outcome(self, out):
        self.last_error = out
        return out

    async def _resolve(self):
        """Runs the on_interrupted resolver once per interrupted journal record (after each start)."""
        j = self._journal
        if j is None or self._on_interrupted is None:
            return
        for i in j.interrupted():
            ent = j.entry(i)
            c = ent[5] or ""
            res, _, cmd = c.partition("/")
            try:
                v = self._on_interrupted({"id": ent[0], "seq": ent[1], "resource": res or None, "command": cmd or None})
                if _is_awaitable(v):
                    v = await v
            except Exception as e:
                v = False
                err = str(e) or "failed"
            else:
                err = "failed"
            if v is None:
                continue
            if not self._budget.take(1):
                self._logf("no flash write budget for the verdict on %s", ent[0])
                continue
            if v is False:
                ok_ = j.write_outcome(i, "v", None, err)
            else:
                ok_ = j.write_outcome(i, "v", dumps(v if isinstance(v, dict) else {}), None)
            if ok_:
                self._verdicts.append((ent[0], ent[1]))
            else:
                self._write_failed()

    def _write_failed(self):
        self._fail_at = ticks_ms()
        self._write_failures += 1

    def _unhealthy(self):
        """storage_failed: the store is unusable this boot, or a write failed less than 60 s ago (and none has
        succeeded since)."""
        if self._store_dead:
            return True
        now = ticks_ms()
        for at in (self._fail_at, self._outbox.fail_at if self._outbox is not None else None):
            if at is not None and ticks_diff(now, at) < STORE_RECOVER_MS:
                return True
        return False

    # -- driven by the connection (edge.py) ------------------------------------------------------------------------

    def _begin(self):
        self._open()
        self._live = Bucket(EVENT_RATE_PER_SECOND, EVENT_BURST)
        self._replay = Bucket(REPLAY_PER_SECOND, REPLAY_BURST)
        self._failures = 0
        self._welcomed = False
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
        self._status(CONNECTING)
        return True

    def _hello(self):
        j = self._journal
        dev = {"lib": "edge-micropython/" + VERSION, "boot": self._boot, "generation": j.gen if j else 0}
        feats = []
        if j is not None:
            feats.append("journal")
            dev["journal"] = {"id": j.id, "slots": j.n}
        if self._outbox.pers_n:
            feats.append("outbox")
        dev["features"] = feats
        dev["outbox"] = {"ram": self._outbox.ram_n, "persistent": self._outbox.pers_n}
        dev["storage"] = self.storage_health()
        d = {"v": PROTOCOL_VERSION, "type": "hello", "fw": self._fw, "heartbeat_s": self._heartbeat_s,
             "max_rx": self._max_rx, "device": dev}
        caps = None
        if self._profile is not None:
            d["profile"] = self._profile
        else:
            caps = self.capability_document()
        if self._codec.binary:
            if caps is not None:
                d["capabilities"] = caps
            return self._codec.encode(d, self)
        return self._codec.hello(d, caps)

    def _on_open(self, tx):
        """The WebSocket is open: send hello."""
        if self._phase != _CONNECTING:
            return False
        self._open()
        self._tx = tx
        self._set_phase(_HELLO)
        self._last_rx = self._phase_at
        self._pinged = False
        try:
            self._wire(True)  # the numbering of this connection
        except Exception as e:
            self._logf("no wire table: %s", e)
            self._drop()
            return False
        self._close_reason = ""
        self._hint_ms = None
        self._conn_welcomed = False
        self._status(CONNECTED)
        try:
            h = self._hello()
        except Exception as e:
            self._logf("hello not encoded: %s", e)
            h = None
        if h is None or not self._send_raw(h):
            self._drop()
            return False
        return True

    def _on_disconnect(self, http_status=0, retry_after_s=None):
        """The connection ended or was refused (401, 503 or 0). retry_after_s: a 503's Retry-After."""
        if self._phase not in (_CONNECTING, _HELLO, _READY):
            return
        self._tx = None
        self._conn_welcomed = False
        # Commands already received still run while their epoch is the latest one; their answers wait for the next
        # welcome (8.5, 12.1 row "3 drop").
        if self._outbox is not None:
            self._outbox.unsend()
        if http_status == 401:
            self.last_error = "unauthorized"
            self._status(UNAUTHORIZED, "401")
        elif http_status == 503:
            self.last_error = "unavailable"
            self._status(UNAVAILABLE, "503")
        else:
            self._status(DISCONNECTED, str(http_status) if http_status else self._close_reason)
        if self._refusal:
            self._refusal = ""
            self._close_reason = ""
            self._hint_ms = None
            self._wait_ms = REFUSAL_MIN_MS + random32() % (REFUSAL_MAX_MS - REFUSAL_MIN_MS + 1)
            self._set_phase(_WAITING)
            self._logf("profile refused; retrying in %d ms", self._wait_ms)
            return
        hint = self._hint_ms
        self._hint_ms = None
        if hint is not None:
            # close server_shutdown: wait exactly the hint (the server spread it); no backoff step.
            self._close_reason = ""
            self._wait_ms = hint
            self._set_phase(_WAITING)
            self._logf("reconnecting in %d ms (server shutdown)", hint)
            return
        if http_status == 503 and retry_after_s is not None:
            self._close_reason = ""
            self._wait_ms = min(retry_after_s * 1000, RETRY_AFTER_MAX_MS)
            self._set_phase(_WAITING)
            self._logf("reconnecting in %d ms (Retry-After)", self._wait_ms)
            return
        # The key is dead (rotated) or another connection holds it (replaced): no point retrying soon (30-60 s).
        if self._close_reason in ("rotated", "replaced") and self._failures < 5:
            self._failures = 5
        self._close_reason = ""
        self._schedule_retry()

    def _tick(self):
        """Timers (spec section 5): no welcome 30 s after hello drops the connection; once ready, the board pings
        after H seconds without a received frame and reconnects when nothing arrives for H + 30 s."""
        if self._phase not in (_HELLO, _READY):
            return
        now = ticks_ms()
        if self._phase == _HELLO:
            if ticks_diff(now, self._phase_at) >= CONNECT_TIMEOUT_MS:
                self._logf("no welcome; reconnecting")
                self._drop()
            return
        quiet = ticks_diff(now, self._last_rx)
        if quiet >= self._hb_ms + HEARTBEAT_GRACE_MS:
            self._logf("nothing from the server for %d ms; reconnecting", quiet)
            self._drop()
        elif quiet >= self._hb_ms and not self._pinged:
            self._pinged = True
            self._send({"v": PROTOCOL_VERSION, "type": "ping"})

    async def _service(self):
        """Runs queued commands, applies desired state, sends due state, outbox records and health. Commands run
        here, not in the reader, so handlers may emit events and report state."""
        while self._queue and self._phase in (_WAITING, _CONNECTING, _HELLO, _READY):
            d, received_at, ok_conn = self._queue.pop(0)
            await self._handle_command(d, received_at, ok_conn)
        await self._apply_desired()
        self._flush_states(False)
        self._housekeeping()

    def _housekeeping(self):
        if self._outbox is None:
            return
        now = ticks_ms()
        if ticks_diff(now, self._expired_at) >= 1000:
            self._expired_at = now
            self._outbox.expire(now)
            self._outbox.flush_drops(now)
        self._pump()
        self._health(now)

    def _on_message(self, msg):
        """One WebSocket message from the server: text (JSON codec) or bytes (compact codec)."""
        if self._phase not in (_HELLO, _READY):
            return
        c = self._codec
        if isinstance(msg, str) == c.binary:
            self._logf("%s message on a %s session ignored", "text" if c.binary else "binary", self.codec)
            return
        d = c.decode(msg, self._logf, self)
        if d is False:  # a compact frame whose length is wrong: the stream cannot be trusted (spec 3.1)
            self._logf("compact frame with a wrong length; closing")
            self._send({"v": PROTOCOL_VERSION, "type": "error", "code": "invalid_frame", "message": ""})
            self._drop()
        elif d is not None:
            self._on_frame(d)

    _on_text = _on_message

    def _on_frame(self, d):
        """One v2 frame (a dict) from the server."""
        now = ticks_ms()
        self._last_rx = now
        self._pinged = False
        t = d.get("type")
        if t == "ping":
            pong = {"v": PROTOCOL_VERSION, "type": "pong"}
            if d.get("id") is not None:
                pong["id"] = d["id"]
            self._send(pong)
        elif t == "welcome":
            self._on_welcome(d)
        elif t == "command":
            seq = _int(d.get("seq"))
            if seq is not None and seq > self._seq_seen:
                self._seq_seen = seq
            if len(self._queue) >= MAX_QUEUED_COMMANDS:
                cid = d.get("id")
                if isinstance(cid, str) and cid:
                    if d.get("journal") is True:
                        self._refuse(cid, "journal_busy", "too many commands waiting", d)
                    else:
                        self._send(self._ref({"v": 2, "type": "ack", "id": cid, "status": "failed", "error": "busy"}, d))
                return
            self._queue.append((d, now, self._conn_welcomed))
        elif t == "event_ack":
            ob = self._outbox
            ids = d.get("ids")
            for rid in ids if isinstance(ids, list) else ():
                if isinstance(rid, str):
                    ob.ack(rid)
            refused = d.get("refused")
            for it in refused if isinstance(refused, list) else ():
                if isinstance(it, dict) and isinstance(it.get("id"), str):
                    self._logf("record %s refused: %s", it["id"], it.get("code"))
                    ob.ack(it["id"])  # final: the record goes
            self._pump()
        elif t == "journal_ack":
            self._retire(d.get("seqs"))
        elif t == "recheck":
            items = d.get("items")
            if isinstance(items, list):
                self._answer_recheck(items)
        elif t == "desired":
            r = self.find(d.get("resource"))
            st = d.get("state")
            if r is None or not isinstance(st, dict):
                self._logf("desired frame for an unknown resource or without a state object; ignored")
                return
            r._desired = st
            r._desired_pending = True  # applied by _service(); the latest one wins
        elif t == "error":
            code = d.get("code")
            code = code if isinstance(code, str) else ""
            rid = d.get("id")
            rec = self._outbox.find(rid) if isinstance(rid, str) and self._outbox is not None else None
            if rec is not None:
                if code in _TRANSIENT_RECORD_ERRORS:
                    # Transient: keep the record and send it again after the pause.
                    rec[_ob.R_SENT] = None
                    wait = _int(d.get("retry_after_ms")) or 1000
                    self._out_pause = (now, min(wait, 60000))
                else:
                    self._logf("record %s refused: %s", rid, code)
                    self._outbox.ack(rid)  # any other error about a record is final
                    self._pump()
                return
            self._logf("server error %s: %s", code or "?", d.get("message") or "")
            if code in _PROFILE_REFUSALS and self._phase == _HELLO:
                # The profile was refused (spec 2.6): stop this attempt and retry only after 2.5-5 minutes, so a
                # fleet built against an unpublished version does not hammer the router.
                self._refusal = code
                self.last_error = code
                self._status(INVALID_CAPABILITIES, code)
                self._drop()
                return
            self._status(SERVER_ERROR, code)
        elif t == "close":
            reason = d.get("reason")
            self._close_reason = reason if isinstance(reason, str) else ""
            self._logf("server closed the connection: %s", self._close_reason)
            hint = _int(d.get("reconnect_after_ms"))
            if self._close_reason == "server_shutdown" and hint is not None and hint >= 0:
                self._hint_ms = hint
            if self._close_reason == "revoked":
                self._close_transport()
                self._tx = None
                self._queue = []
                self._conn_welcomed = False
                self._outbox.unsend()
                self._phase = _REVOKED
                self._revoked_key = self._key
                self.last_error = "revoked"
                self._status(REVOKED)
            else:
                self._drop()
        # Unknown types are ignored, so newer servers can add frames.

    def _on_welcome(self, d):
        if isinstance(d.get("endpoint_id"), str) and d["endpoint_id"]:
            self.endpoint_id = d["endpoint_id"]  # the compact welcome leaves it out
        hb = _int(d.get("heartbeat_s"))
        self._hb_ms = (hb if hb and hb > 0 else (self._heartbeat_s or HEARTBEAT_DEFAULT_S)) * 1000
        a, p, u = d.get("accepted"), d.get("pending"), d.get("unavailable")
        self._accepted = a if isinstance(a, dict) else {}
        self._pending = p if isinstance(p, dict) else {}
        self._unavailable = u if isinstance(u, dict) else {}
        # A new session: commands of the old epoch still queued are refused stale_session when their turn comes.
        epoch = _int(d.get("epoch"))
        if self._phase == _READY and epoch != self._epoch and self._outbox is not None:
            self._outbox.unsend()  # a re-welcome on the same socket: records in flight are sent again
        self._epoch = epoch
        self._conn_welcomed = True
        gen = _int(d.get("generation"))
        if gen is not None and gen > 0 and gen != self._gen:
            self._adopt_generation(gen)
        lim = d.get("limits")
        if isinstance(lim, dict):
            self._limits(lim)
        first = self._phase == _HELLO
        self._phase = _READY
        self._failures = 0
        self._welcomed = True
        self._welcomes += 1
        if first:
            for r in self._resources:
                if r._state is not None and r._history in (None, "off"):
                    r._state_pending = True
        self._retire(d.get("journal_ack"))
        self._status(READY, self.endpoint_id)
        # Acks of commands that finished while disconnected, and verdicts of the resolver (late evidence, 4.5).
        unsent, self._unsent = self._unsent, []
        for f in unsent:
            self._send_ack(f)
        verdicts, self._verdicts = self._verdicts, []
        for cid, seq in verdicts:
            self._send(self._outcome_for(cid, seq, "journal"))
        rc = d.get("recheck")
        if isinstance(rc, list):
            self._answer_recheck(rc)
        self._pump()

    def _adopt_generation(self, gen):
        """The platform's generation (5.1). The journal header stores it; records of another generation count as
        evicted from now on. The boot number of this boot stays as announced, so every (generation, boot) pair of
        this store stays unique."""
        self._logf("generation %d (was %d)", gen, self._gen)
        self._gen = gen
        if self._journal is not None and not self._journal.set_gen(gen):
            self._write_failed()

    def _limits(self, lim):
        ev, eb = _int(lim.get("events_per_s")), _int(lim.get("event_burst"))
        if ev and eb and (ev, eb) != (self._live.rate, self._live.burst):
            self._live = Bucket(ev, eb)
        rv, rb = _int(lim.get("replay_per_s")), _int(lim.get("replay_burst"))
        if rv and rb and (rv, rb) != (self._replay.rate, self._replay.burst):
            self._replay = Bucket(rv, rb)
        w = _int(lim.get("event_window"))
        if w and w > 0:
            self._window = w

    def _retire(self, seqs):
        if self._journal is not None and isinstance(seqs, list):
            self._journal.retire([s for s in seqs if _int(s) is not None])

    # -- commands --------------------------------------------------------------------------------------------------

    async def _handle_command(self, d, received_at, ok_conn=True):
        """The receive path (4.4): epoch, admission deadline, dedupe, replay protection, latest-wins, journal
        reservation, then the run. Everything up to the handler call is synchronous, so a session change (welcome,
        close) can never interleave with an admission; a handler that awaits is reconciled, not cancelled: it
        finishes, and its ack goes on the current connection or after the next welcome."""
        cid = d.get("id")
        if not isinstance(cid, str) or not cid:
            return  # cannot answer without an id
        jt = d.get("journal") is True
        if jt:
            self._fault(3, d)
        epoch = _int(d.get("epoch"))
        if not ok_conn or self._epoch is None or epoch != self._epoch:
            return self._refuse(cid, "stale_session", "the command is for another session", d)
        ttl = d.get("ttl_ms")
        if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) and ticks_diff(ticks_ms(), received_at) >= ttl:
            return self._refuse(cid, "expired", "the admission deadline passed", d)
        a = self._ref({"v": PROTOCOL_VERSION, "type": "ack", "id": cid}, d)
        r = self.find(d.get("resource"))
        if r is None:
            a["status"] = "failed"
            a["error"] = "unknown_resource"
            return self._send_ack(dumps(a))
        seq = _int(d.get("seq")) or 0
        j = self._journal if jt else None
        if jt:
            # Journal-tracked commands are deduplicated only from the journal, never from the RAM window (4.4).
            i = j.find(cid) if j is not None else -1
            if i >= 0:
                return self._replay_journal(i, d)
        else:
            stored = r._find_answer(cid)
            if stored is not None:
                return self._send_ack(self._ref(stored[:-1] + ',"replayed":true}', d))  # a repeated id: the first answer
        if j is not None and seq <= j.hwm():
            return self._refuse(cid, "stale_command", "the command is older than the journal's high-water mark", d)
        name = d.get("command")
        key = "%s/%s" % (r.key, name)
        if d.get("order") == "latest" and seq < self._latest.get(key, 0):
            return self._refuse(cid, "superseded", "a newer command of the same kind ran", d)
        c = r._find_command(name)
        args = d.get("args")
        if c is not None and (args is False or _missing(c.schema, args)):
            # Args that do not decode with the profile's types (compact), or without a field the input schema
            # requires: refused before execution.
            return self._refuse(cid, "invalid_args", "the arguments do not match the command", d)
        if c is None or (args is not None and not isinstance(args, dict)):
            a["status"] = "failed"
            a["error"] = "unknown_command" if c is None else "invalid_args"
            frame = dumps(a)
            if not jt:
                r._store_answer(cid, frame)
            return self._send_ack(frame)
        slot = -1
        if jt:
            if j is None or self._unhealthy():
                return self._refuse(cid, "storage_failed", "no working journal on this device", d)
            slot = j.pick()
            if slot < 0:
                return self._refuse(cid, "journal_full", "every journal slot holds an unresolved command", d)
            if not self._budget.take(2):
                return self._refuse(cid, "journal_busy", "the flash write budget is spent; try later", d)
            self._send(self._ref({"v": 2, "type": "stage", "id": cid, "stage": "received"}, d))
            if not j.write_intent(slot, cid, seq, key):
                self._write_failed()
                return self._refuse(cid, "storage_failed", "the journal write failed", d)
            self._fail_at = None
            self._fault(4, d)
            self._send(self._ref({"v": 2, "type": "stage", "id": cid, "stage": "executing"}, d))
        if seq > self._latest.get(key, 0):
            self._latest[key] = seq
        if jt:
            self._fault(5, d)
        self._running = cid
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
        self._running = None
        if jt:
            self._fault(6, d)
        try:
            frame = dumps(a)
        except Exception:
            a.pop("result", None)
            a["status"] = "failed"
            a["error"] = "failed"
            self._logf("result of %s is not JSON-encodable", name)
            frame = dumps(a)
        full = a.get("result")
        if len(frame) > MAX_FRAME_BYTES - 64:
            # Larger than any frame: answered without the result (result_truncated), status kept.
            a.pop("result", None)
            a["result_truncated"] = True
            frame = dumps(a)
        elif a["status"] == "done":
            bad = self._check("r", r.key, name, a["result"])
            if bad:
                self._logf("result of %s does not fit the profile: %s", name, bad)
                del a["result"]
                a["status"] = "failed"
                a["error"] = "invalid_result"
                frame = dumps(a)
        if jt:
            done = a["status"] == "done"
            recorded = j.write_outcome(slot, "d" if done else "f", dumps(full) if done else None,
                                       None if done else a["error"])
            if recorded:
                self._fail_at = None
            else:
                self._write_failed()  # the entry stays executing: interrupted after a restart, never "failed"
            self._fault(7, d)
            frame = frame[:-1] + ',"recorded":%s}' % ("true" if recorded else "false")
            if not recorded:
                self._unrecorded[cid] = frame  # this boot's answer to duplicates and rechecks
        else:
            r._store_answer(cid, frame)
        self._send_ack(frame)

    def _replay_journal(self, i, d):
        ent = self._journal.entry(i)
        cid, st = ent[0], ent[3]
        if st == "x":
            held = self._unrecorded.get(cid)
            if held is not None:  # it finished this boot but its outcome write failed: the held result
                return self._send_ack(self._ref(held[:-1] + ',"replayed":true}', d))
            return self._send(self._ref({"v": 2, "type": "stage", "id": cid, "stage": "executing"}, d))
        if st == "i":
            return self._send_ack(dumps({"v": 2, "type": "outcome", "id": cid, "seq": ent[1], "status": "executing",
                                         "interrupted": True}))
        result, rt, err = self._journal.detail(i)
        done = err is None if st == "v" else st == "d"
        f = '{"v":2,"type":"ack","id":%s,"status":"%s","result":%s,"error":%s,"replayed":true,"recorded":true%s}' % (
            dumps(cid), "done" if done else "failed", result or "null", "null" if err is None else dumps(err),
            ',"result_truncated":true' if rt else "")
        return self._send_ack(self._ref(f, d))

    def _refuse(self, cid, code, message, d=None):
        # A refusal before execution: the command definitely did not run (2.3).
        self._send(self._ref({"v": 2, "type": "error", "id": cid, "code": code, "message": message}, d))

    def _ref(self, f, d):
        """Compact sessions name the attempt by seq, and an ack its command by resource and command (the codec
        keeps no command memory): adds them from the command d to the frame f (a dict, or JSON text). JSON
        frames stay as they are."""
        if not self._codec.binary or d is None:
            return f
        seq = _int(d.get("seq")) or 0
        if isinstance(f, str):  # later keys win when the codec reads the text back
            return f[:-1] + ',"seq":%d,"resource":%s,"command":%s}' % (seq, dumps(d.get("resource")),
                                                                           dumps(d.get("command")))
        f["seq"] = seq
        f["resource"] = d.get("resource")
        f["command"] = d.get("command")
        return f

    def _send_ack(self, frame):
        if self._phase == _READY and self._send(frame):
            return
        if len(self._unsent) >= MAX_UNSENT_ACKS:
            self._unsent.pop(0)  # the oldest: the journal or the dedup window still answers its recheck
        self._unsent.append(frame)

    def _fault(self, point, d):
        if self.test_fault is not None and self.test_fault(point, d):
            self._logf("test fault: connection dropped at boundary %d", point)
            self._drop()

    def _outcome_for(self, cid, seq, tracking, gen=None, boot=None):
        """The answer to one recheck item (4.5)."""
        o = {"v": 2, "type": "outcome", "id": cid, "seq": seq}
        j = self._journal
        if gen is not None and gen != self._gen:
            o["status"] = "forgotten"
            return o
        if cid == self._running:
            o["status"] = "executing"
            return o
        i = j.find(cid) if j is not None else -1
        if i >= 0:
            st = j.entry(i)[3]
            held = self._unrecorded.get(cid) if st == "x" else None
            if held is not None:  # finished this boot, outcome write failed: the held result, recorded false
                a = json.loads(held)
                o["status"] = a.get("status")
                o["result"] = a.get("result")
                if a.get("error") is not None:
                    o["error"] = a["error"]
                o["recorded"] = False
                return o
            if st in "xi":
                o["status"] = "executing"
                if st == "i":
                    o["interrupted"] = True
                return o
            result, rt, err = j.detail(i)
            done = err is None if st == "v" else st == "d"
            o["status"] = "done" if done else "failed"
            o["result"] = json.loads(result) if result else None
            if err is not None:
                o["error"] = err
            if st == "v":
                o["resolved"] = True
            o["recorded"] = True
            return o
        for r in self._resources:
            stored = r._find_answer(cid)
            if stored is not None:
                try:
                    a = json.loads(stored)
                except ValueError:
                    break
                o["status"] = a.get("status")
                o["result"] = a.get("result")
                if a.get("error") is not None:
                    o["error"] = a["error"]
                return o
        if tracking == "journal" and j is not None and seq is not None and seq > j.evicted_max():
            o["status"] = "not_executed"
        elif tracking == "volatile" and boot == self._boot and seq is not None and seq > self._seq_seen:
            o["status"] = "not_executed"
        else:
            o["status"] = "forgotten"
        return o

    def _answer_recheck(self, items):
        for it in items:
            if not isinstance(it, dict):
                continue
            cid = it.get("id")
            if not isinstance(cid, str) or not cid:
                continue
            o = self._outcome_for(cid, _int(it.get("seq")), it.get("tracking"), _int(it.get("generation")),
                                  _int(it.get("boot")))
            if self._send(o):
                self.rechecks_answered += 1

    # -- desired state, state, outbox, health -------------------------------------------------------------------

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
            self._sseq += 1
            frame = '{"v":2,"type":"state","resource":%s,"state":%s,"sseq":%d,"age_ms":%d}' % (
                dumps(r.key), r._state, self._sseq, max(0, ticks_diff(now, r._state_at)))
            if self._send(frame):
                r._state_pending = False
                r._state_ever_sent = True
                r._state_sent_at = now

    def _pump(self):
        """Sends outbox records, oldest first, within the window and the live and replay rate limits (5.3)."""
        if self._phase != _READY or self._outbox is None:
            return
        now = ticks_ms()
        if self._out_pause is not None:
            if ticks_diff(now, self._out_pause[0]) < self._out_pause[1]:
                return
            self._out_pause = None
        ob = self._outbox
        inflight = 0
        for rec in ob.recs:
            if rec[R_SENT] is not None:
                inflight += 1
        for rec in ob.recs:
            replay = rec[R_W] < self._welcomes
            sent = rec[R_SENT]
            if sent is not None:
                if ticks_diff(now, sent) < RESEND_MS:
                    continue
                # No answer for 30 s: send it once more (dedupe on the platform absorbs a repeat).
            elif inflight >= self._window:
                break
            r = self.find(rec[R_RES]) if rec[R_KIND] == "s" else None
            if r is not None and not replay and r._state_ever_sent and ticks_diff(now, r._state_sent_at) < STATE_INTERVAL_MS:
                continue
            body = ob.body(rec)
            if body is None:  # a persistent record that cannot be read back: it is lost
                self._logf("outbox record %s unreadable; dropped", _ob.rid(rec))
                ob._remove(rec)
                return
            if replay:
                if not self._replay.take(1, SEND_MARGIN):
                    continue
            elif rec[R_KIND] != "s" and not self._live.take(1, SEND_MARGIN):
                continue
            age = ""
            if rec[R_T] is not None:
                age = ',"age_ms":%d' % max(0, ticks_diff(now, rec[R_T]))
            if not self._send('{"v":2,%s,"replay":%s%s}' % (body, "true" if replay else "false", age)):
                return
            if sent is None:
                inflight += 1
            rec[R_SENT] = now
            ob.sending(rec)
            if r is not None:
                r._state_ever_sent = True
                r._state_sent_at = now

    def _health(self, now):
        if self._phase != _READY:
            return
        if self._health_at is not None and ticks_diff(now, self._health_at) < HEALTH_CHANGE_MS:
            return
        h = self.storage_health()
        deg = ",".join(h["degraded"])
        if self._health_deg is None:
            self._health_deg = deg  # hello carried the first block
            self._health_text = dumps(h)
            self._health_at = now
            return
        text = dumps(h)
        due = deg != self._health_deg or (text != self._health_text and ticks_diff(now, self._health_at) >= HEALTH_INTERVAL_MS)
        if due and self._send('{"v":2,"type":"health","storage":%s}' % text):
            self._health_deg = deg
            self._health_text = text
            self._health_at = now

    # -- internals -------------------------------------------------------------------------------------------------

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
        """Sends one v2 frame (a dict, or JSON text) through the codec."""
        if self._phase not in (_HELLO, _READY) or self._tx is None:
            return False
        try:
            data = self._codec.encode(frame, self)
        except Exception as e:
            self._logf("frame not sent: %s", e)
            return False
        return self._send_raw(data)

    def _send_raw(self, data):
        # An encoded frame: str (JSON) or bytes (compact).
        if len(data) > MAX_FRAME_BYTES or self._tx is None:
            return False
        try:
            return self._tx(data) is not False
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


def _in_range(v, lo, hi):
    return v is None or (_int(v) is not None and lo <= v <= hi)


def _check_delivery(c):
    if c.delivery is not None and c.delivery not in _PRESETS:
        return "delivery must be online_only, queue_until_expiry, desired_state or confirmed"
    if c.tracking not in (None, "journal"):
        return 'tracking may only be "journal" (a stricter override)'
    if c.retry not in (None, "never"):
        return 'retry may only be "never" (a stricter override)'
    if not _in_range(c.max_queue_s, 0, 86400):
        return "max_queue_s must be 0-86400"
    preset = c.delivery or _CLASS_PRESET.get(c.cls, "confirmed")
    if preset == "online_only" and c.max_queue_s:
        return "max_queue_s must be 0 with online_only"
    if not _in_range(c.max_trigger_age_s, 1, 86400):
        return "max_trigger_age_s must be 1-86400"
    return ""


def _check_event(e):
    if e.durability not in (None, "ram", "persistent"):
        return "durability must be ram or persistent"
    if e.fallback not in (None, "none", "ram"):
        return "fallback must be none or ram"
    if e.fallback == "ram" and e.durability != "persistent":
        return 'fallback "ram" is for persistent events only'
    if e.overflow not in (None, "drop_oldest", "drop_newest"):
        return "overflow must be drop_oldest or drop_newest"
    if not _in_range(e.max_age_s, 1, 604800):
        return "max_age_s must be 1-604800"
    return ""
