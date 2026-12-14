# AgentRuntime Edge for MicroPython - the acknowledged event outbox (Edge reliability spec, section 5.2).
# SPDX-License-Identifier: MIT
#
# Every event, history state and drop report is an outbox record with an id "<generation>.<boot>.<hseq>". It stays
# until the platform answers event_ack (stored, or refused for good). Records live in RAM (at most 32 records and
# 8 KB) or, for events declared persistent, in store slots "o0"... (at most 64 records of at most 256 bytes each),
# written before emit() returns "persisted". The connection (core.py) sends them, oldest first, within the window and
# rate limits; this module keeps them, applies the capacity and overflow rules and keeps the drop reports.
#
# A record is a short list (MicroPython has no __slots__, so a class instance would carry a dict): see the R_
# indexes. A persistent record keeps no text in RAM; it is read back from its slot when it is sent. Writing and
# loading persistent records is in outbox_store.py, imported on first use: a board without a persistent store never
# loads it.
import json

try:
    from time import ticks_diff
except ImportError:  # CPython

    def ticks_diff(a, b):
        return a - b


# emit() outcomes (section 5.2). ok(outcome) is true for the first two.
PERSISTED = "persisted"
BUFFERED_VOLATILE = "buffered_volatile"
REJECTED_CAPACITY = "rejected_capacity"
REJECTED_BUDGET = "rejected_budget"
REJECTED_SIZE = "rejected_size"
STORAGE_FAILED = "storage_failed"
REJECTED_RATE = "rejected_rate"
NOT_ACCEPTED = "not_accepted"

PERSISTENT_RECORD_BYTES = 256
RAM_RECORD_OFFLINE_BYTES = 1024
MAX_DROP_RANGES = 32
DROP_WRITE_MS = 60000  # a drop report that covers persistent records is written at most once a minute

# Record fields. KIND: "e" event, "s" history state, "d" drop report. REST: the fields after "type" and "id" (RAM
# records only). T: ticks when made (None after a restart: age unknown). SLOT: store slot, -1 in RAM. SENT: ticks
# when sent on this connection, or None. W: welcomes seen when made (records made before the current welcome are
# replayed; -1 after a restart). DROP (drop reports only): [ranges, count, reason, needs a flash write].
R_G, R_B, R_H, R_KIND, R_RES, R_EV, R_REST, R_T, R_SLOT, R_SENT, R_W, R_SIZE, R_AGE, R_DROP = range(14)


def ok(outcome):
    """True when emit() kept the event (persisted or buffered_volatile)."""
    return outcome == PERSISTED or outcome == BUFFERED_VOLATILE


def parse_id(rid):
    """(generation, boot, hseq) of a record id, or None."""
    try:
        g, b, h = rid.split(".")
        return int(g), int(b), int(h)
    except Exception:
        return None


def rid(r):
    return "%d.%d.%d" % (r[R_G], r[R_B], r[R_H])


class Outbox:
    def __init__(self, store, new_id, budget, ram_n=32, ram_bytes=8192, pers_n=64, undo_id=None):
        self.store = store
        self.new_id = new_id  # () -> (generation, boot, hseq)
        self.undo_id = undo_id  # (hseq): gives back a number no record kept (no false gap)
        self.budget = budget
        self.ram_n = ram_n
        self.ram_bytes = ram_bytes
        self.pers_n = pers_n if store is not None and store.persistent else 0
        self.recs = []  # oldest first by (generation, boot, hseq)
        self.n_ram = 0
        self.b_ram = 0
        self.n_pers = 0
        self.free = list(range(self.pers_n))
        self.boot = 0  # this boot's number (core sets it): drop reports cover only this boot's records
        self.drops = {}  # (resource, event, reason) -> the drop report still collecting
        self.dropped_total = 0
        self.fallbacks_total = 0
        self.write_failures = 0
        self.fail_at = None  # ticks of the last failed flash write; cleared by a successful one
        self._drop_written = None

    # -- loading -------------------------------------------------------------------------------------------------------

    def load(self):
        """Reads the persistent records left from earlier boots: they keep their ids and are replayed."""
        from .outbox_store import load

        load(self)

    # -- text ----------------------------------------------------------------------------------------------------------

    def body(self, r):
        """The record's frame fields, without braces, "v", "replay" and the age; None when it cannot be read."""
        if r[R_SLOT] >= 0 and not (r[R_KIND] == "d" and r[R_DROP][3]):
            t = self.store.read("o%d" % r[R_SLOT])
            if t:
                t = t.strip()
                return t[1:-1]
            if r[R_KIND] != "d":
                return None
        if r[R_KIND] == "d":
            x = r[R_DROP]
            return '"type":"events_dropped","id":"%s","resource":%s,"event":%s,"ranges":%s,"count":%d,"reason":"%s"' % (
                rid(r), json.dumps(r[R_RES]), json.dumps(r[R_EV]), json.dumps(x[0]).replace(" ", ""), x[1], x[2])
        return '"type":"%s","id":"%s",%s' % ("state" if r[R_KIND] == "s" else "event", rid(r), r[R_REST])

    # -- adding --------------------------------------------------------------------------------------------------------

    def add(self, kind, res, ev, rest, persistent, fallback, overflow, max_age, ready, live_ok, now, w):
        """Keeps a new record. rest: its fields after "type" and "id" (JSON, no braces). Returns an emit() outcome."""
        size = len(rest) + 48
        r = None
        fb = False
        if persistent:
            if self.pers_n == 0:
                out = STORAGE_FAILED
            else:
                from .outbox_store import add

                out, r = add(self, kind, res, ev, rest, size, overflow, max_age, now, w)
            if out == PERSISTED or out == REJECTED_CAPACITY:
                return out
            if fallback != "ram":
                if r is not None and self.undo_id is not None:
                    self.undo_id(r[R_H])
                return out
            fb = True
        out = None
        if size > (self.ram_bytes if ready else RAM_RECORD_OFFLINE_BYTES):
            out = REJECTED_SIZE
        while out is None and (self.n_ram >= self.ram_n or self.b_ram + size > self.ram_bytes):
            if ready and not live_ok:
                out = REJECTED_RATE
            elif overflow == "drop_newest" or not self._evict(kind, res, ev, False, now):
                out = REJECTED_CAPACITY
        if out is not None:
            if r is not None and self.undo_id is not None:
                self.undo_id(r[R_H])  # a fallback that found no room either
            return out
        if r is None:
            r = self._rec(kind, res, ev, rest, max_age, now, w)
        r[R_SIZE] = size
        self.n_ram += 1
        self.b_ram += size
        self.recs.append(r)
        if fb:
            self.fallbacks_total += 1
        return BUFFERED_VOLATILE

    def _rec(self, kind, res, ev, rest, max_age, now, w):
        g, b, h = self.new_id()
        return [g, b, h, kind, res, ev, rest, now, -1, None, w, 0, max_age, None]

    def _evict(self, kind, res, ev, persistent, now):
        """drop_oldest: drops the oldest unsent record of the same declaration kept the same way. False when there is
        none (the new record is then refused: rejected_capacity)."""
        for r in self.recs:
            if (r[R_KIND] == kind and r[R_RES] == res and r[R_EV] == ev and r[R_SENT] is None and r[R_B] == self.boot
                    and (r[R_SLOT] >= 0) == persistent):
                self._remove(r)
                self._dropped(r, "overflow", now)
                return True
        return False

    # -- drop reports --------------------------------------------------------------------------------------------------

    def _dropped(self, r, reason, now):
        self.dropped_total += 1
        if r[R_KIND] != "e" or r[R_B] != self.boot:
            # History states have no event name for a drop report, and a report's ranges are read against its own
            # (generation, boot): records of an earlier boot cannot be covered. Their hseq stays a gap.
            return
        key = (r[R_RES], r[R_EV], reason, r[R_G])
        d = self.drops.get(key)
        h = r[R_H]
        if d is not None and d[R_SENT] is None:
            rg = d[R_DROP][0]
            if rg and rg[-1][1] + 1 == h:
                rg[-1][1] = h
            elif len(rg) < MAX_DROP_RANGES:
                rg.append([h, h])
            else:
                d = None
        else:
            d = None
        if d is None:
            d = self._rec("d", r[R_RES], r[R_EV], None, None, now, 0)
            d[R_DROP] = [[[h, h]], 0, reason, False]
            self.drops[key] = d
            self.recs.append(d)
        d[R_DROP][1] += 1
        if r[R_SLOT] >= 0 or d[R_SLOT] >= 0:
            d[R_DROP][3] = True  # covers persistent records: written to flash too (flush_drops)

    def flush_drops(self, now):
        """Writes drop reports that cover persistent records, at most once a minute."""
        if self.pers_n == 0 or (self._drop_written is not None and ticks_diff(now, self._drop_written) < DROP_WRITE_MS):
            return
        from .outbox_store import flush_drops

        flush_drops(self, now)

    def sending(self, r):
        """A drop report is being sent: it stops collecting (later drops start a new one)."""
        if r[R_KIND] == "d":
            for k in list(self.drops):
                if self.drops[k] is r:
                    del self.drops[k]

    # -- acks and expiry -----------------------------------------------------------------------------------------------

    def find(self, record_id):
        k = parse_id(record_id)
        if k is None:
            return None
        g, b, h = k
        for r in self.recs:
            if r[R_H] == h and r[R_B] == b and r[R_G] == g:
                return r
        return None

    def ack(self, record_id):
        """event_ack named the record (stored, duplicate or refused for good): it goes."""
        r = self.find(record_id)
        if r is None:
            return False
        self._remove(r)
        self.sending(r)
        return True

    def _remove(self, r):
        self.recs.remove(r)
        if r[R_SLOT] >= 0:
            self.store.remove("o%d" % r[R_SLOT])  # its delete was paid for when it was written
            self.free.append(r[R_SLOT])
            self.n_pers -= 1
        elif r[R_KIND] != "d":
            self.n_ram -= 1
            self.b_ram -= r[R_SIZE]

    def expire(self, now):
        """Drops unsent records older than their event's max_age_s (uptime, this boot only)."""
        for r in list(self.recs):
            a = r[R_AGE]
            if a and r[R_T] is not None and r[R_SENT] is None and ticks_diff(now, r[R_T]) > a * 1000:
                self._remove(r)
                self._dropped(r, "expired", now)

    def unsend(self):
        """The connection ended: nothing is in flight any more."""
        for r in self.recs:
            r[R_SENT] = None

    # -- health --------------------------------------------------------------------------------------------------------

    def oldest_age_ms(self, now, uptime_ms):
        m = None
        for r in self.recs:
            a = uptime_ms if r[R_T] is None else ticks_diff(now, r[R_T])
            if m is None or a > m:
                m = a
        return m
