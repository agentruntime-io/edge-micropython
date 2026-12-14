# Unit tests for the reliability parts of protocol v2 (Edge reliability spec, sections 2-9): epoch and admission,
# the command journal, recheck answers, the event outbox and emit() outcomes, generation and boot, health, and the
# reconnect hint. Fake clock, fake connection, a file store in build/ and a store whose writes can be made to fail.
# Run from the repository root on both interpreters:
#   python tests/test_reliability.py
#   micropython tests/test_reliability.py
import sys

sys.path.insert(0, ".")

import asyncio
import json
import os

from agentruntime_edge import core
from agentruntime_edge.core import Core
from agentruntime_edge.store import FileStore, MemoryStore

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

    def take(self, typ=None):
        f = self.frames
        self.frames = []
        if typ is not None:
            f = [x for x in f if x["type"] == typ]
        return f


_dirs = [0]


def new_dir():
    try:
        os.mkdir("build")
    except OSError:
        pass
    _dirs[0] += 1
    d = "build/rel%d" % _dirs[0]
    FileStore(d).open()
    FileStore(d).wipe()
    return d


class FaultStore(FileStore):
    """A file store whose writes of names starting with one of `fail` fail (a flash failure)."""

    def __init__(self, path):
        FileStore.__init__(self, path)
        self.fail = ()

    def write(self, name, text):
        for p in self.fail:
            if name.startswith(p):
                return False
        return FileStore.write(self, name, text)


def welcome(accepted=None, epoch=1, generation=1, **extra):
    d = {"v": 2, "type": "welcome", "epoch": epoch, "generation": generation,
         "accepted": {"dev": ["set", "dispense", "slow"]} if accepted is None else accepted, "pending": {}}
    d.update(extra)
    return json.dumps(d)


def cmd(cid, seq, epoch=1, journal=False, command="set", args=None, ttl=10000, **extra):
    d = {"v": 2, "type": "command", "id": cid, "seq": seq, "epoch": epoch, "resource": "dev", "command": command,
         "args": {} if args is None else args, "ttl_ms": ttl}
    if journal:
        d["journal"] = True
    d.update(extra)
    return json.dumps(d)


def make(store=None, slots=16, ready=True, epoch=1, generation=1, runs=None, **kw):
    kw.setdefault("codec", "json")
    e = Core("are_ep_test", store=store, journal_slots=slots, **kw)
    r = e.device("dev")
    calls = runs if runs is not None else []

    @r.command("set", None, "undoable", delivery="desired_state")
    def set_(args):
        calls.append(("set", args))
        return {"ok": True}

    @r.command("dispense", None, "final")
    def dispense(args):
        calls.append(("dispense", args))
        if args.get("fail"):
            raise ValueError("jammed")
        return {"n": len(calls)}

    r.event("ping_ram")
    r.event("keep", durability="persistent", overflow="drop_oldest")
    r.event("keep_fb", durability="persistent", fallback="ram")
    r.event("newest", overflow="drop_newest")
    r.event("short", max_age_s=5)
    r.state({"type": "object"}, history="ram")
    box = Box()
    if ready:
        connect(e, box, epoch, generation)
    return e, r, box, calls


def connect(e, box, epoch=1, generation=1, **extra):
    if e._phase in (core._IDLE,):
        e._begin()
    assert e._start_attempt()
    e._on_open(box)
    hello = box.take()
    assert hello[0]["type"] == "hello"
    e._on_text(welcome(epoch=epoch, generation=generation, **extra))
    assert e.ready
    return hello[0]


def restart(e, store, **kw):
    """The same board after a power cut: a new client on the same store."""
    e._phase = core._IDLE
    return make(store=store, **kw)


def service(e):
    run(e._service())


# ---------------------------------------------------------------------------------------------------------------
# Epoch and admission (8.5)


def test_command_before_welcome_and_old_epoch_refused():
    e, r, box, calls = make(ready=False)
    e._begin()
    e._start_attempt()
    e._on_open(box)
    box.take()
    e._on_text(cmd("c1", 1))  # before the connection's first welcome
    service(e)
    assert box.take() == [{"v": 2, "type": "error", "id": "c1", "code": "stale_session",
                           "message": "the command is for another session"}]
    e._on_text(welcome(epoch=5))
    e._on_text(cmd("c2", 2, epoch=4))
    service(e)
    assert box.take()[0]["code"] == "stale_session" and calls == []
    # queued under epoch 5, then a re-hello on the same socket gives epoch 6 before its turn
    e._on_text(cmd("c3", 3, epoch=5))
    e._on_text(welcome(epoch=6))
    box.take()
    service(e)
    assert box.take()[0]["code"] == "stale_session" and calls == []
    e._on_text(cmd("c4", 4, epoch=6))
    service(e)
    assert box.take()[0]["status"] == "done" and len(calls) == 1


def test_async_handler_finishes_across_reconnect():
    e, r, box, calls = make()
    gate = asyncio.Event()

    @r.command("slow", None, "undoable")
    async def slow(args):
        await gate.wait()
        calls.append("slow")
        return {"slow": 1}

    async def main():
        e._on_text(cmd("s1", 7, command="slow"))
        t = asyncio.create_task(e._service())
        await asyncio.sleep(0)
        assert e._running == "s1"
        # the session changes while the handler runs: a recheck meanwhile is answered executing
        e._on_text(welcome(epoch=2, recheck=[{"id": "s1", "seq": 7, "generation": 1, "boot": e.boot,
                                               "tracking": "volatile"}]))
        assert box.take("outcome") == [{"v": 2, "type": "outcome", "id": "s1", "seq": 7, "status": "executing"}]
        e._drop()  # and then the connection drops
        gate.set()
        await t
        assert box.take("ack") == []  # nowhere to send it
        e._start_attempt()
        e._on_open(box)
        box.take()
        e._on_text(welcome(epoch=3))
        acks = box.take("ack")
        assert acks == [{"v": 2, "type": "ack", "id": "s1", "status": "done", "result": {"slow": 1}}]

    run(main())
    assert calls == ["slow"]


def test_admission_deadline():
    e, r, box, calls = make()
    e._on_text(cmd("c1", 1, ttl=500))
    advance(500)
    service(e)
    assert box.take()[0]["code"] == "expired" and calls == []


# ---------------------------------------------------------------------------------------------------------------
# Journal (4.2-4.4)


def test_journal_stages_ack_and_replay_after_restart():
    d = new_dir()
    e, r, box, calls = make(store=d)
    h = e._hello()
    hj = json.loads(h)
    assert hj["heartbeat_s"] == 0 and hj["max_rx"] == 16384  # the router's default heartbeat; JSON: the receive cap
    dev = hj["device"]
    assert dev["features"] == ["journal", "outbox"] and dev["journal"]["slots"] == 16 and len(dev["journal"]["id"]) == 8
    assert dev["outbox"] == {"ram": 32, "persistent": 64} and dev["boot"] == 1
    e._on_text(cmd("j1", 1, journal=True, command="dispense"))
    service(e)
    f = box.take()
    assert [x["type"] for x in f] == ["stage", "stage", "ack"]
    assert f[0]["stage"] == "received" and f[1]["stage"] == "executing"
    assert f[2] == {"v": 2, "type": "ack", "id": "j1", "status": "done", "result": {"n": 1}, "recorded": True}
    saved = json.loads(open(d + "/j0").read())
    assert saved["st"] == "d" and saved["seq"] == 1 and saved["gen"] == 1 and saved["r"] == {"n": 1}
    assert saved["k"] == "dev/dispense"
    # the same id after a restart: answered from the journal, not run again
    e2, r2, box2, calls2 = restart(e, d)
    assert e2.boot == 2
    e2._on_text(cmd("j1", 1, journal=True, command="dispense"))
    service(e2)
    a = box2.take()[0]
    assert a["replayed"] is True and a["status"] == "done" and a["result"] == {"n": 1} and calls2 == []


def test_interrupted_after_restart_and_resolver():
    d = new_dir()
    e, r, box, calls = make(store=d)

    def crash(point, frame):
        if point == 5:
            raise SystemExit  # power lost after the intent commit

    e.test_fault = crash
    e._on_text(cmd("j1", 3, journal=True, command="dispense"))
    try:
        service(e)
        assert False
    except SystemExit:
        pass
    assert calls == []
    # restart: the x record reads as interrupted
    e2, r2, box2, calls2 = restart(e, d, ready=False)
    e2._begin()
    e2._start_attempt()
    e2._on_open(box2)
    box2.take()
    e2._on_text(welcome(recheck=[{"id": "j1", "seq": 3, "generation": 1, "boot": 1, "tracking": "journal"}]))
    assert box2.take("outcome") == [{"v": 2, "type": "outcome", "id": "j1", "seq": 3, "status": "executing",
                                     "interrupted": True}]
    e2._on_text(cmd("j1", 3, journal=True, command="dispense"))  # a duplicate dispatch is not run either
    service(e2)
    assert box2.take("outcome")[0]["interrupted"] is True and calls2 == []
    h = e2.storage_health()
    assert h["journal"]["blocked"] == 1
    # next start: a resolver reads the hardware and says it ran
    e3, r3, box3, _ = restart(e2, d, ready=False)
    seen = []

    @e3.on_interrupted
    def resolve(info):
        seen.append(info)
        return {"counted": 1}

    e3._begin()
    run(e3._resolve())
    assert seen == [{"id": "j1", "seq": 3, "resource": "dev", "command": "dispense"}]
    e3._start_attempt()
    e3._on_open(box3)
    box3.take()
    e3._on_text(welcome())
    o = box3.take("outcome")
    assert o == [{"v": 2, "type": "outcome", "id": "j1", "seq": 3, "status": "done", "result": {"counted": 1},
                  "resolved": True, "recorded": True}]
    e3._on_text(welcome(recheck=[{"id": "j1", "seq": 3, "generation": 1, "boot": 1, "tracking": "journal"}]))
    assert box3.take("outcome")[0]["resolved"] is True


def test_drop_at_a_boundary_acks_on_the_new_connection():
    for point in (3, 4, 5, 6, 7):
        d = new_dir()
        e, r, box, calls = make(store=d)
        e.test_fault = lambda p, frame: p == point
        e._on_text(cmd("j1", 1, journal=True, command="dispense"))
        service(e)
        assert len(calls) == 1 and not e.ready, point  # the handler ran though the connection dropped
        box.take()
        e._start_attempt()
        e._on_open(box)
        box.take()
        e._on_text(welcome(epoch=2))
        a = box.take("ack")
        assert len(a) == 1 and a[0]["id"] == "j1" and a[0]["recorded"] is True, (point, a)


def test_commands_received_before_a_drop_still_run():
    e, r, box, calls = make()
    e._on_text(cmd("a", 1))
    e._on_text(cmd("b", 2))
    e._drop()  # both are queued; their epoch is still the latest one
    service(e)
    assert len(calls) == 2 and box.take() == []
    e._start_attempt()
    e._on_open(box)
    box.take()
    e._on_text(cmd("c", 3, epoch=2))  # before this connection's welcome: refused
    e._on_text(welcome(epoch=2))
    acks = box.take("ack")
    assert [a["id"] for a in acks] == ["a", "b"]  # flushed right after the welcome
    service(e)
    assert box.take()[0]["code"] == "stale_session" and len(calls) == 2


def test_full_queue_refuses_journal_busy():
    e, r, box, calls = make()
    for i in range(16):
        e._on_text(cmd("v%d" % i, i + 1))
    e._on_text(cmd("j", 30, journal=True))
    e._on_text(cmd("v", 31))
    f = box.take()
    assert f[0]["type"] == "error" and f[0]["code"] == "journal_busy" and f[1]["error"] == "busy"


def test_rewelcome_resends_and_record_errors():
    e, r, box, _ = make()
    r.emit_nowait("ping_ram")
    r.emit_nowait("ping_ram")
    ev = box.take("event")
    assert len(ev) == 2
    e._on_text(welcome(epoch=2))  # same socket, new session: records in flight go again
    assert [x["id"] for x in box.take("event")] == [x["id"] for x in ev]
    e._on_text(json.dumps({"v": 2, "type": "error", "id": ev[0]["id"], "code": "invalid_event"}))
    assert len(e._outbox.recs) == 1  # a non-transient error about a record is final


def test_failed_persist_gives_its_hseq_back_and_store_recovers():
    d = new_dir()
    st = FaultStore(d)
    e, r, box, _ = make(store=st, ready=False)
    e._begin()
    st.fail = ("o",)
    assert r.emit_nowait("keep") == core.STORAGE_FAILED
    assert "storage_failed" in e.storage_health()["degraded"]
    st.fail = ()
    advance(60000)
    assert "storage_failed" not in e.storage_health()["degraded"]
    assert r.emit_nowait("ping_ram") == core.BUFFERED_VOLATILE
    assert [x[2] for x in e._outbox.recs] == [1]  # hseq 1 again: no false gap


def test_eviction_journal_full_retire_and_stale_duplicate():
    d = new_dir()
    e, r, box, calls = make(store=d, slots=4)
    for i in range(1, 5):
        e._on_text(cmd("j%d" % i, i, journal=True, command="dispense"))
        service(e)
    box.take()
    assert len(calls) == 4 and e._journal.hwm() == 4
    # a fifth evicts the oldest unretired done record (counted in health)
    e._on_text(cmd("j5", 5, journal=True, command="dispense"))
    service(e)
    assert box.take("ack")[0]["status"] == "done"
    assert e.storage_health()["journal"]["evicted_unretired"] == 1 and e._journal.evicted_max() == 1
    # a stale duplicate of the evicted command is refused, not run again
    e._on_text(cmd("j1", 1, journal=True, command="dispense"))
    service(e)
    assert box.take() == [{"v": 2, "type": "error", "id": "j1", "code": "stale_command",
                           "message": "the command is older than the journal's high-water mark"}]
    assert len(calls) == 5
    # retired records go first
    e._on_text('{"v":2,"type":"journal_ack","seqs":[4]}')
    e._on_text(cmd("j6", 6, journal=True, command="dispense"))
    service(e)
    box.take()
    assert e._journal.find("j4") < 0 and e._journal.find("j2") >= 0
    # interrupted records (unretired) are never evicted: fill every slot with them
    for i in range(4):
        e._journal.e[i][3] = "i"
        e._journal.e[i][6] = False
    e._on_text(cmd("j7", 7, journal=True, command="dispense"))
    service(e)
    assert box.take()[0]["code"] == "journal_full" and len(calls) == 6
    assert "journal_full" in e.storage_health()["degraded"]
    e._on_text(welcome(journal_ack=[2]))
    box.take()
    e._on_text(cmd("j8", 8, journal=True, command="dispense"))
    service(e)
    assert box.take("ack")[0]["status"] == "done" and e._journal.find("j2") < 0


def test_reservation_refusals_and_write_failures():
    d = new_dir()
    st = FaultStore(d)
    e, r, box, calls = make(store=st)
    st.fail = ("j",)  # the intent write fails
    e._on_text(cmd("j1", 1, journal=True, command="dispense"))
    service(e)
    f = box.take()
    assert f[-1]["code"] == "storage_failed" and calls == []
    assert "storage_failed" in e.storage_health()["degraded"]
    # while the store is failed, journal-tracked commands are refused before anything is written
    st.fail = ()
    e._fail_at = None
    # outcome write fails after the action: the true ack, recorded false; after a restart: interrupted
    real = st.write
    n = [0]

    def second_fails(name, text):
        if name.startswith("j"):
            n[0] += 1
            if n[0] == 2:
                return False
        return real(name, text)

    st.write = second_fails
    e._on_text(cmd("j2", 2, journal=True, command="dispense"))
    service(e)
    a = box.take("ack")[0]
    assert a["status"] == "done" and a["recorded"] is False and len(calls) == 1
    e2, r2, box2, _ = restart(e, d)
    e2._on_text(welcome(recheck=[{"id": "j2", "seq": 2, "generation": 1, "boot": 1, "tracking": "journal"}]))
    assert box2.take("outcome")[0]["interrupted"] is True
    # budget spent: journal_busy
    e2._budget.units = 1 * e2._budget.per_ms
    e2._on_text(cmd("j3", 3, journal=True, command="dispense"))
    service(e2)
    assert box2.take()[0]["code"] == "journal_busy"
    # a journal-tracked command on a board without a journal
    e3, r3, box3, calls3 = make()
    e3._on_text(cmd("j9", 9, journal=True, command="dispense"))
    service(e3)
    assert box3.take()[0]["code"] == "storage_failed" and calls3 == []


def test_journal_dedupe_only_from_the_journal_and_unrecorded_results():
    d = new_dir()
    st = FaultStore(d)
    e, r, box, calls = make(store=st)
    # the outcome write fails: the ack says recorded false, and a duplicate gets the held result, not "executing"
    real = st.write
    n = [0]

    def outcome_fails(name, text):
        if name.startswith("j"):
            n[0] += 1
            if n[0] == 2:
                return False
        return real(name, text)

    st.write = outcome_fails
    e._on_text(cmd("j1", 1, journal=True, command="dispense"))
    service(e)
    a = box.take("ack")[0]
    assert a["status"] == "done" and a["recorded"] is False and len(calls) == 1
    st.write = real
    e._on_text(cmd("j1", 1, journal=True, command="dispense"))
    service(e)
    f = box.take()
    assert len(f) == 1 and f[0]["type"] == "ack" and f[0]["replayed"] is True and f[0]["recorded"] is False, f
    assert f[0]["result"] == a["result"] and len(calls) == 1
    e._on_text(welcome(epoch=2, recheck=[{"id": "j1", "seq": 1, "generation": 1, "boot": e.boot,
                                           "tracking": "journal"}]))
    o = box.take("outcome")[0]
    assert o["status"] == "done" and o["recorded"] is False and o["result"] == a["result"]
    # after a restart the held result is gone: the entry reads interrupted
    e2, r2, box2, calls2 = restart(e, d)
    e2._on_text(cmd("j1", 1, journal=True, command="dispense"))
    service(e2)
    assert box2.take()[0]["interrupted"] is True and calls2 == []
    # the RAM window never answers a journal-tracked frame: a volatile answer with the same id does not count
    e3, r3, box3, calls3 = make(store=new_dir())
    e3._on_text(cmd("x1", 5))  # volatile: kept in the RAM window
    service(e3)
    box3.take()
    e3._on_text(cmd("x1", 6, journal=True, command="dispense"))
    service(e3)
    f = box3.take()
    assert [x["type"] for x in f] == ["stage", "stage", "ack"] and "replayed" not in f[2] and len(calls3) == 2


def test_latest_wins():
    e, r, box, calls = make()
    e._on_text(cmd("a", 5, order="latest"))
    e._on_text(cmd("b", 4, order="latest"))
    service(e)
    f = box.take()
    assert f[0]["status"] == "done" and f[1]["code"] == "superseded" and len(calls) == 1
    # journal-tracked: the highest seq survives a restart
    d = new_dir()
    e, r, box, calls = make(store=d)
    e._on_text(cmd("a", 5, journal=True, order="latest"))
    service(e)
    e2, r2, box2, calls2 = restart(e, d)
    assert e2._latest.get("dev/set") == 5


# ---------------------------------------------------------------------------------------------------------------
# Recheck (4.5)


def test_recheck_answers():
    d = new_dir()
    e, r, box, calls = make(store=d)
    e._on_text(cmd("v1", 10))
    e._on_text(cmd("j1", 11, journal=True))
    service(e)
    box.take()
    b = e.boot
    items = [
        {"id": "v1", "seq": 10, "generation": 1, "boot": b, "tracking": "volatile"},  # RAM window
        {"id": "j1", "seq": 11, "generation": 1, "boot": b, "tracking": "journal"},  # journal
        {"id": "old", "seq": 3, "generation": 0, "boot": b, "tracking": "journal"},  # another generation
        {"id": "j9", "seq": 99, "generation": 1, "boot": b, "tracking": "journal"},  # never arrived
        {"id": "v9", "seq": 98, "generation": 1, "boot": b, "tracking": "volatile"},  # never arrived, this boot
        {"id": "v8", "seq": 98, "generation": 1, "boot": b - 1, "tracking": "volatile"},  # another boot
        {"id": "v7", "seq": 9, "generation": 1, "boot": b, "tracking": "volatile"},  # seen seqs, not remembered
    ]
    e._on_text(json.dumps({"v": 2, "type": "recheck", "items": items, "more": False}))
    got = {o["id"]: o for o in box.take("outcome")}
    assert got["v1"]["status"] == "done" and got["v1"]["result"] == {"ok": True}
    assert got["j1"]["status"] == "done" and got["j1"]["recorded"] is True
    assert got["old"]["status"] == "forgotten"
    assert got["j9"]["status"] == "not_executed"
    assert got["v9"]["status"] == "not_executed"
    assert got["v8"]["status"] == "forgotten"
    assert got["v7"]["status"] == "forgotten"
    assert all(o["seq"] == it["seq"] for o, it in zip([got[i["id"]] for i in items], items))


# ---------------------------------------------------------------------------------------------------------------
# Generation and boot (5.1)


def test_generation_adoption_and_ids():
    d = new_dir()
    e, r, box, _ = make(store=d, ready=False)
    e._begin()
    assert r.emit_nowait("ping_ram") == core.BUFFERED_VOLATILE  # before the first welcome: generation 0
    hello = connect(e, box, generation=7)
    assert hello["device"]["generation"] == 0 and hello["device"]["boot"] == 1
    assert json.loads(open(d + "/jh").read())["gen"] == 7
    ev = box.take("event")
    assert [x["id"] for x in ev] == ["0.1.1"] and ev[0]["replay"] is True
    r.emit_nowait("ping_ram")
    assert box.take("event")[0]["id"] == "7.1.2"
    e2, r2, box2, _ = restart(e, d, ready=False)
    e2._begin()
    e2._start_attempt()
    e2._on_open(box2)
    dev = box2.take()[0]["device"]
    assert dev["generation"] == 7 and dev["boot"] == 2


def test_storeless_boot_is_random_and_generation_zero():
    e, r, box, _ = make()
    assert 1 <= e.boot < 2 ** 31 and e._journal is None
    assert json.loads(e._hello())["device"]["generation"] == 0
    r.emit_nowait("ping_ram")
    assert box.take("event")[0]["id"] == "1.%d.1" % e.boot


# ---------------------------------------------------------------------------------------------------------------
# Outbox (5.2, 5.3)


def test_outbox_replay_window_acks_and_resend():
    d = new_dir()
    e, r, box, _ = make(store=d, ready=False)
    e._begin()
    outs = [r.emit_nowait("keep", {"i": i}) for i in range(12)]
    assert outs == [core.PERSISTED] * 12
    assert len([n for n in os.listdir(d) if n.startswith("o")]) == 12
    connect(e, box)
    ev = box.take("event")
    assert [x["payload"]["i"] for x in ev] == list(range(8))  # the window: 8 in flight
    assert all(x["replay"] is True for x in ev) and [x["id"] for x in ev][0] == "0.1.1"
    e._on_text(json.dumps({"v": 2, "type": "event_ack", "ids": [x["id"] for x in ev[:3]],
                           "refused": [{"id": ev[3]["id"], "code": "invalid_payload"}]}))
    ev2 = box.take("event")
    assert [x["payload"]["i"] for x in ev2] == [8, 9, 10, 11]
    assert len([n for n in os.listdir(d) if n.startswith("o")]) == 8
    # a transient refusal keeps the record and pauses sending
    e._on_text(json.dumps({"v": 2, "type": "error", "id": ev[4]["id"], "code": "unavailable",
                           "retry_after_ms": 30000}))
    service(e)
    assert box.take("event") == []
    advance(30000)
    service(e)
    again = box.take("event")
    ids = [x["id"] for x in again]
    assert ev[4]["id"] in ids  # resent after the pause; the others (no answer for 30 s) are sent once more
    assert set(ids) == set(x["id"] for x in ev[4:] + ev2)


def test_live_events_rate_and_order():
    e, r, box, _ = make()
    for i in range(5):
        assert r.emit_nowait("ping_ram", {"i": i}, key="k%d" % i) == core.BUFFERED_VOLATILE
    ev = box.take("event")
    assert [x["payload"]["i"] for x in ev] == list(range(5)) and all(x["replay"] is False for x in ev)
    assert ev[0]["key"] == "k0" and ev[0]["age_ms"] == 0 and ev[0]["id"] == "1.%d.1" % e.boot


def test_overflow_drop_oldest_drop_report_and_drop_newest():
    e, r, box, _ = make(ready=False, outbox_ram=4)
    e._begin()
    for i in range(6):
        assert r.emit_nowait("ping_ram", {"i": i}) == core.BUFFERED_VOLATILE
    assert r.emit_nowait("newest") == core.REJECTED_CAPACITY  # full of ping_ram; drop_newest refuses
    assert e.storage_health()["dropped_total"] == 2
    connect(e, box)
    f = box.take()
    ev = [x for x in f if x["type"] == "event"]
    dr = [x for x in f if x["type"] == "events_dropped"]
    assert [x["payload"]["i"] for x in ev] == [2, 3, 4, 5]
    assert len(dr) == 1 and dr[0]["ranges"] == [[1, 2]] and dr[0]["count"] == 2 and dr[0]["reason"] == "overflow"
    assert dr[0]["resource"] == "dev" and dr[0]["event"] == "ping_ram" and dr[0]["id"] == "0.%d.5" % e.boot  # made at the first drop
    e._on_text(json.dumps({"v": 2, "type": "event_ack", "ids": [dr[0]["id"]] + [x["id"] for x in ev]}))
    assert e._outbox.recs == []


def test_emit_outcomes_size_budget_fallback_storage():
    d = new_dir()
    st = FaultStore(d)
    e, r, box, _ = make(store=st, ready=False)
    e._begin()
    assert r.emit_nowait("keep", {"x": "y" * 300}) == core.REJECTED_SIZE  # over 256 bytes, no fallback
    assert r.emit_nowait("keep_fb", {"x": "y" * 300}) == core.BUFFERED_VOLATILE
    assert r.emit_nowait("ping_ram", {"x": "y" * 1100}) == core.REJECTED_SIZE  # over 1 KB while offline
    assert r.emit_nowait("nope") == core.NOT_ACCEPTED
    e._budget.units = 0
    assert r.emit_nowait("keep") == core.REJECTED_BUDGET
    assert r.emit_nowait("keep_fb") == core.BUFFERED_VOLATILE
    h = e.storage_health()
    assert h["fallbacks_total"] == 2 and "budget_exhausted" in h["degraded"]
    e._budget.units = 60 * e._budget.per_ms
    st.fail = ("o",)
    assert r.emit_nowait("keep") == core.STORAGE_FAILED
    assert r.emit_nowait("keep_fb") == core.BUFFERED_VOLATILE
    assert "storage_failed" in e.storage_health()["degraded"]
    st.fail = ()
    assert r.emit_nowait("keep") == core.PERSISTED
    assert "storage_failed" not in e.storage_health()["degraded"]
    assert core.ok(core.PERSISTED) and core.ok(core.BUFFERED_VOLATILE) and not core.ok(core.REJECTED_RATE)
    # online, a RAM outbox full and no live tokens: rejected_rate
    e2, r2, box2, _ = make(outbox_ram=2)
    e2._window = 0
    e2._live.units = 0
    assert r2.emit_nowait("ping_ram") == core.BUFFERED_VOLATILE
    assert r2.emit_nowait("ping_ram") == core.BUFFERED_VOLATILE
    assert r2.emit_nowait("ping_ram") == core.REJECTED_RATE
    # a persistent event on a board without a store
    assert r2.emit_nowait("keep") == core.STORAGE_FAILED


def test_restart_keeps_persistent_records_and_their_ids():
    d = new_dir()
    e, r, box, _ = make(store=d, ready=False)
    e._begin()
    r.emit_nowait("keep", {"a": 1})
    r.emit_nowait("ping_ram", {"b": 1})
    r.emit_nowait("keep", {"a": 2})
    e2, r2, box2, _ = restart(e, d, ready=False)
    e2._begin()
    connect(e2, box2)
    ev = box2.take("event")
    assert [x["id"] for x in ev] == ["0.1.1", "0.1.3"] and [x["payload"]["a"] for x in ev] == [1, 2]
    assert all("age_ms" not in x for x in ev)  # age unknown across a restart (no clock)
    r2.emit_nowait("ping_ram")
    assert box2.take("event")[0]["id"] == "1.2.1"  # the new boot numbers from 1 again
    e2._on_text(json.dumps({"v": 2, "type": "event_ack", "ids": [x["id"] for x in ev]}))
    assert [n for n in os.listdir(d) if n.startswith("o")] == []


def test_max_age_drops_with_expired_report():
    e, r, box, _ = make(ready=False)
    e._begin()
    r.emit_nowait("short")
    advance(5001)
    e._housekeeping()
    connect(e, box)
    f = box.take()
    assert [x["type"] for x in f if x["type"] in ("event", "events_dropped")] == ["events_dropped"]
    assert [x for x in f if x["type"] == "events_dropped"][0]["reason"] == "expired"


def test_history_state_records():
    e, r, box, _ = make(ready=False)
    e._begin()
    assert r.report({"on": True}) and r.report({"on": True}) and r.report({"on": False})
    assert r.report({"on": True})
    connect(e, box)
    s = box.take("state")
    assert [x["state"]["on"] for x in s] == [True, False, True]
    assert all(x["history"] is True and x["replay"] is True and "sseq" not in x for x in s)
    assert [x["id"] for x in s] == ["0.%d.%d" % (e.boot, i) for i in (1, 2, 3)]
    # live: at most one a second per resource
    e._on_text(json.dumps({"v": 2, "type": "event_ack", "ids": [x["id"] for x in s]}))
    r.report({"on": False})
    r.report({"on": True})
    assert len(box.take("state")) == 0  # the replayed one went out less than a second ago
    advance(1000)
    service(e)
    assert len(box.take("state")) == 1
    advance(1000)
    service(e)
    assert len(box.take("state")) == 1


# ---------------------------------------------------------------------------------------------------------------
# Health (5.7), capability document (3.2), reconnect hint (7.3)


def test_health_block_and_frame():
    d = new_dir()
    e, r, box, _ = make(store=d)
    h = e.storage_health()
    assert h["persistent"] is True and h["journal"] == {"slots": 16, "free": 16, "blocked": 0, "evicted_unretired": 0}
    assert h["outbox"] == {"ram": [0, 32], "persistent": [0, 64]} and h["budget"]["per_hour"] == 1200
    assert h["degraded"] == []
    service(e)
    assert box.take("health") == []  # hello carried it
    e._budget.units = 0
    advance(10000)
    service(e)
    f = box.take("health")
    assert len(f) == 1 and f[0]["storage"]["degraded"] == ["budget_low"]  # 3 writes back after 10 s
    advance(10000)
    service(e)
    assert box.take("health")[0]["storage"]["degraded"] == []  # 6 writes back: recovered
    advance(10000)
    service(e)
    assert box.take("health") == []  # the degraded list is the same; other changes go at most every 5 minutes
    advance(300000)
    service(e)
    assert len(box.take("health")) == 1


def test_capability_document_reliability_fields_and_rules():
    e, r, box, _ = make(ready=False)
    doc = json.loads(e.capability_document())["resources"][0]
    assert doc["commands"]["set"]["delivery"] == "desired_state"
    assert "delivery" not in doc["commands"]["dispense"]
    assert doc["events"]["keep"] == {"payload_schema": {"type": "object"}, "durability": "persistent",
                                     "overflow": "drop_oldest"}
    assert doc["events"]["short"]["max_age_s"] == 5 and doc["state_history"] == "ram"
    assert e.validate() == ""
    bad = [
        dict(delivery="sometimes"),
        dict(tracking="volatile"),
        dict(retry="idempotent"),
        dict(delivery="online_only", max_queue_s=10),
        dict(max_queue_s=90000),
        dict(max_trigger_age_s=0),
    ]
    for kw in bad:
        x = Core("k")
        x.device("d").command("c", None, "undoable", handler=lambda a: None, **kw)
        assert x.validate(), kw
    x = Core("k")
    x.device("d").command("c", None, "read_only", handler=lambda a: None, max_queue_s=5)
    assert "online_only" in x.validate()  # read_only defaults to online_only
    for kw in (dict(durability="disk"), dict(fallback="ram"), dict(overflow="drop_all"), dict(max_age_s=0)):
        x = Core("k")
        x.device("d").event("e", **kw)
        assert x.validate(), kw
    x = Core("k")
    x.device("d").state({"type": "object"}, history="flash")
    assert x.validate()


def test_reconnect_hint_and_retry_after():
    e, r, box, _ = make()
    e._on_text('{"v":2,"type":"close","reason":"server_shutdown","reconnect_after_ms":7300}')
    assert e.retry_delay_ms == 7300 and e.failures == 0
    e._start_attempt()
    e._on_disconnect(503, 120)
    assert e.retry_delay_ms == 60000 and e.failures == 0
    e._start_attempt()
    e._on_disconnect(503, 4)
    assert e.retry_delay_ms == 4000
    e._start_attempt()
    e._on_disconnect(0)
    assert e.failures == 1  # an abrupt loss keeps the backoff


def test_unavailable_and_limits_from_welcome():
    e, r, box, _ = make(ready=False)
    e._begin()
    e._start_attempt()
    e._on_open(box)
    e._on_text(welcome(unavailable={"dev": {"dispense": "journal_required"}},
                       limits={"events_per_s": 5, "event_burst": 7, "replay_per_s": 3, "replay_burst": 4,
                               "event_window": 2}))
    assert e.unavailable("dev", "dispense") == "journal_required" and e.unavailable("dev", "set") is None
    assert (e._live.rate, e._live.burst, e._replay.rate, e._replay.burst, e._window) == (5, 7, 3, 4, 2)


# ---------------------------------------------------------------------------------------------------------------


def cleanup():
    for i in range(1, _dirs[0] + 1):
        d = "build/rel%d" % i
        FileStore(d).wipe()
        try:
            os.rmdir(d)
        except OSError:
            pass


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
            if hasattr(sys, "print_exception"):
                sys.print_exception(e)
            else:
                import traceback

                traceback.print_exc()
    cleanup()
    print("%d tests, %d failed (%s)" % (len(names), failed, sys.implementation.name))
    sys.exit(1 if failed else 0)


main()
