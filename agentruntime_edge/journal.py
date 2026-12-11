# AgentRuntime Edge for MicroPython - the persistent command journal (Edge reliability spec, section 4.3).
# SPDX-License-Identifier: MIT
#
# One record per journal-tracked command, in a fixed number of slots (4-64, default 16) of a store (store.py). A record
# is written twice: the intent ("x", executing) before the handler runs, and the outcome ("d" done or "f" failed)
# after it. A record still "x" when the board starts again reads as "i" (interrupted: it may or may not have run). A
# resolver verdict on an interrupted record is written as "v". Retirement (control has committed the outcome) is a RAM
# flag set by journal_ack; it costs no write.
#
# Record (at most 256 bytes): {"id", "seq", "gen", "st", "r", "rt", "e", "em", "k"}. r is the result (null and rt true
# when over 192 bytes), e the error, em the largest seq evicted through this slot ("evicted max"), k "resource/command"
# (left out when the record would be over 256 bytes). Records of another generation count as evicted.
import json

ENTRY_BYTES = 256
RESULT_BYTES = 192
ERROR_BYTES = 64

# RAM entry: [id, seq, gen, st, em, c, retired]
_ID, _SEQ, _GEN, _ST, _EM, _C, _RET = range(7)


def _q(s):
    return json.dumps(s)


class Journal:
    def __init__(self, store, slots=16):
        self.store = store
        self.n = slots
        self.e = [None] * slots
        self.id = ""
        self.gen = 0
        self.evicted_unretired = 0  # unretired done/failed records overwritten (health)

    # -- loading -------------------------------------------------------------------------------------------------------

    def load(self, rnd):
        """Reads the header and the slots. A missing header starts a new journal (new id, generation 0). False when
        the header cannot be written."""
        hdr = None
        t = self.store.read("jh")
        if t:
            try:
                hdr = json.loads(t)
            except ValueError:
                hdr = None
        jid = hdr.get("id") if isinstance(hdr, dict) else None
        if isinstance(jid, str) and len(jid) == 8:
            self.id = jid
            g = hdr.get("gen")
            self.gen = g if isinstance(g, int) and g > 0 else 0
        else:
            self.id = "%08x" % rnd
            self.gen = 0
            if not self.save_header():
                return False
        for i in range(self.n):
            t = self.store.read("j%d" % i)
            if not t:
                continue
            try:
                d = json.loads(t)
                ent = [d["id"], int(d["seq"]), int(d.get("gen") or 0), d["st"], int(d.get("em") or 0), d.get("k"), False]
            except Exception:
                continue  # unreadable: treated as empty (its seq is lost; the hwm may be lower than it was)
            if ent[_ST] == "x":
                ent[_ST] = "i"  # it was executing when the board stopped
            self.e[i] = ent
        return True

    def save_header(self):
        return self.store.write("jh", '{"id":%s,"gen":%d}' % (_q(self.id), self.gen))

    def set_gen(self, gen):
        """Adopts the generation from welcome. True when stored (or unchanged)."""
        if gen == self.gen:
            return True
        self.gen = gen
        return self.save_header()

    # -- lookups -------------------------------------------------------------------------------------------------------

    def _live(self, ent):
        return ent is not None and ent[_GEN] == self.gen

    def find(self, cid):
        for i, ent in enumerate(self.e):
            if self._live(ent) and ent[_ID] == cid:
                return i
        return -1

    def entry(self, i):
        return self.e[i]

    def evicted_max(self):
        m = 0
        for ent in self.e:
            if self._live(ent) and ent[_EM] > m:
                m = ent[_EM]
        return m

    def hwm(self):
        m = self.evicted_max()
        for ent in self.e:
            if self._live(ent) and ent[_SEQ] > m:
                m = ent[_SEQ]
        return m

    def interrupted(self):
        """Slots holding an interrupted record of the current generation."""
        return [i for i, ent in enumerate(self.e) if self._live(ent) and ent[_ST] == "i"]

    def latest(self):
        """(resource/command, seq) of every record that ran or was admitted, for latest-wins after a restart."""
        return [(ent[_C], ent[_SEQ]) for ent in self.e if self._live(ent) and ent[_C]]

    def detail(self, i):
        """(result JSON text or None, result truncated, error) from the slot's record on the store."""
        t = self.store.read("j%d" % i)
        try:
            d = json.loads(t)
            r = d.get("r")
            return (None if r is None else json.dumps(r)), bool(d.get("rt")), d.get("e")
        except Exception:
            return None, True, None

    # -- slots ---------------------------------------------------------------------------------------------------------

    def pick(self):
        """A slot a new record may use, or -1 (journal_full). Order: empty or another generation's; then retired
        done/failed/verdict/interrupted records, oldest first; then unretired done/failed/verdict, oldest first.
        Never an executing record or an unretired interrupted one."""
        b1 = b2 = -1
        s1 = s2 = 0
        for i, ent in enumerate(self.e):
            if not self._live(ent):
                return i
            st, seq = ent[_ST], ent[_SEQ]
            if ent[_RET] and st in "dfvi":
                if b1 < 0 or seq < s1:
                    b1, s1 = i, seq
            elif not ent[_RET] and st in "dfv":
                if b2 < 0 or seq < s2:
                    b2, s2 = i, seq
        return b1 if b1 >= 0 else b2

    def counts(self):
        """(free, blocked): slots without a current record; executing and unretired interrupted records."""
        free = blocked = 0
        for ent in self.e:
            if not self._live(ent):
                free += 1
            elif ent[_ST] == "x" or (ent[_ST] == "i" and not ent[_RET]):
                blocked += 1
        return free, blocked

    def retire(self, seqs):
        n = 0
        for ent in self.e:
            if self._live(ent) and ent[_SEQ] in seqs and not ent[_RET]:
                ent[_RET] = True
                n += 1
        return n

    # -- writes --------------------------------------------------------------------------------------------------------

    def _text(self, cid, seq, st, em, c, result, rt, err):
        if result is not None and len(result) > RESULT_BYTES:
            result, rt = None, True
        if err is not None:
            err = str(err)[:ERROR_BYTES]
        while True:
            t = '{"id":%s,"seq":%d,"gen":%d,"st":"%s","r":%s,"rt":%s,"e":%s,"em":%d%s}' % (
                _q(cid), seq, self.gen, st, "null" if result is None else result, "true" if rt else "false",
                "null" if err is None else _q(err), em, ',"k":%s' % _q(c) if c else "")
            if len(t) <= ENTRY_BYTES:
                return t
            if result is not None:
                result, rt = None, True
            elif c:
                c = None
            elif err:
                err = err[: len(err) // 2] if len(err) > 1 else None
            else:
                return None  # the id alone is too long

    def write_intent(self, i, cid, seq, c):
        """Commits the "x" record of a command about to run into slot i. False when the write failed (nothing ran)."""
        old = self.e[i]
        em = 0
        if self._live(old):
            em = max(old[_EM], old[_SEQ])
            if not old[_RET]:
                self.evicted_unretired += 1
        t = self._text(cid, seq, "x", em, c, None, False, None)
        if t is None or not self.store.write("j%d" % i, t):
            return False
        self.e[i] = [cid, seq, self.gen, "x", em, c, False]
        return True

    def write_outcome(self, i, st, result, err):
        """Commits the outcome ("d", "f" or "v") of the record in slot i. False when the write failed: the record
        stays as it was ("x" reads as interrupted after a restart)."""
        ent = self.e[i]
        t = self._text(ent[_ID], ent[_SEQ], st, ent[_EM], ent[_C], result, False, err)
        if t is None or not self.store.write("j%d" % i, t):
            return False
        ent[_ST] = st
        return True
