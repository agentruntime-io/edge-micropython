# AgentRuntime Edge for MicroPython - the persistent part of the event outbox: loading the records left from earlier
# boots, writing a persistent record, and writing drop reports that cover persistent records. outbox.py imports it on
# first use, so a board without a persistent store never loads it.
# SPDX-License-Identifier: MIT
import json

from .outbox import (
    R_G, R_B, R_H, R_REST, R_SLOT, R_DROP, PERSISTED, REJECTED_CAPACITY, REJECTED_SIZE, REJECTED_BUDGET,
    STORAGE_FAILED, PERSISTENT_RECORD_BYTES, parse_id,
)


def load(ob):
    """Reads the persistent records left from earlier boots: they keep their ids and are replayed."""
    loaded = []
    for i in range(ob.pers_n):
        t = ob.store.read("o%d" % i)
        if not t:
            continue
        try:
            d = json.loads(t)
            g, b, h = parse_id(d["id"])
            typ = d["type"]
            kind = "d" if typ == "events_dropped" else ("s" if typ == "state" else "e")
            drop = [d["ranges"], d["count"], d["reason"], False] if kind == "d" else None
            r = [g, b, h, kind, d.get("resource"), d.get("event"), None, None, i, None, -1, 0, None, drop]
        except Exception:
            ob.store.remove("o%d" % i)
            continue
        ob.free.remove(i)
        ob.n_pers += 1
        loaded.append(r)
    loaded.sort(key=lambda r: (r[R_G], r[R_B], r[R_H]))
    ob.recs = loaded + ob.recs


def add(ob, kind, res, ev, rest, size, overflow, max_age, now, w):
    """Writes a new persistent record. Returns (outcome, record or None): PERSISTED and REJECTED_CAPACITY are final;
    any other outcome may fall back to RAM (the record keeps its id)."""
    r = None
    if ob.pers_n == 0:
        return STORAGE_FAILED, None
    if size > PERSISTENT_RECORD_BYTES:
        return REJECTED_SIZE, None
    if ob.budget.left() < 2:  # the write, and the delete after the ack
        return REJECTED_BUDGET, None
    if ob.n_pers >= ob.pers_n and (overflow == "drop_newest" or not ob._evict(kind, res, ev, True, now)):
        return REJECTED_CAPACITY, None  # capacity has its own rule; fallback is for budget, size and flash failures
    ob.budget.take(2)
    r = ob._rec(kind, res, ev, rest, max_age, now, w)
    slot = ob.free.pop(0)
    text = "{" + ob.body(r) + "}"
    if len(text) <= PERSISTENT_RECORD_BYTES and ob.store.write("o%d" % slot, text):
        ob.fail_at = None
        r[R_SLOT] = slot
        r[R_REST] = None  # the text is in flash now
        ob.n_pers += 1
        ob.recs.append(r)
        return PERSISTED, r
    ob.free.insert(0, slot)
    if len(text) > PERSISTENT_RECORD_BYTES:
        return REJECTED_SIZE, r
    ob.write_failures += 1
    ob.fail_at = now
    return STORAGE_FAILED, r


def flush_drops(ob, now):
    """Writes one drop report that covers persistent records (the caller limits this to once a minute)."""
    for d in ob.drops.values():
        x = d[R_DROP]
        if not x[3]:
            continue
        new = d[R_SLOT] < 0
        if new:
            if not ob.free or not ob.budget.take(2):
                continue
            slot = ob.free.pop(0)
        else:
            if not ob.budget.take(1):
                continue
            slot = d[R_SLOT]
        text = "{" + ob.body(d) + "}"
        ob._drop_written = now
        x[3] = False
        if len(text) <= PERSISTENT_RECORD_BYTES and ob.store.write("o%d" % slot, text):
            ob.fail_at = None
            if new:
                d[R_SLOT] = slot
                ob.n_pers += 1
        else:
            if new:
                ob.free.insert(0, slot)
            if len(text) <= PERSISTENT_RECORD_BYTES:
                ob.write_failures += 1
                ob.fail_at = now
        return  # one write per call
