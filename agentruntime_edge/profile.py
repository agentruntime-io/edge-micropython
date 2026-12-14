# AgentRuntime Edge for MicroPython - device profiles: the profile reference of Edge(profile=...) and the check of
# the declarations against the profile's wire table. Imported on first use, only when a profile is given.
# SPDX-License-Identifier: MIT


def _int(v):
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def profile_ref(p):
    # Edge(profile=(number, version, hash)): hash as 8 bytes or 16 hex characters. Returns the v2 form or None.
    try:
        number, version, h = p
        if not isinstance(h, str):
            from binascii import hexlify

            h = hexlify(bytes(h)).decode()
        if _int(number) is None or _int(version) is None or len(h) != 16:
            return None
        int(h, 16)
        return {"number": number, "version": version, "hash": h.lower()}
    except Exception:
        return None


def check_profile(core):
    """With a profile (Core.validate): the reference is well formed, and every declared resource, command and event
    is in its table (the handlers get names from it)."""
    if core._profile is None:
        return "profile must be (number, version, hash), hash 8 bytes or 16 hex characters"
    t = core._table
    if not isinstance(t, dict) or t.get("mode") != "profile" or not isinstance(t.get("resources"), list):
        return 'a profile needs its wire table: table={"mode": "profile", "resources": [...]}'
    tp = t.get("profile")
    if isinstance(tp, dict):
        p = core._profile
        if tp.get("number") != p["number"] or tp.get("version") != p["version"] or (
                str(tp.get("hash", p["hash"])).lower() != p["hash"]):
            return "the table is for another profile version"
    for r in core._resources:
        tr = None
        for x in t["resources"]:
            if isinstance(x, dict) and x.get("key") == r.key:
                tr = x
        if tr is None:
            return "resource %s: not in the profile" % r.key
        names = [c.get("name") for c in tr.get("commands") or ()]
        for c in r._commands:
            if c.name not in names:
                return "resource %s: command %s: not in the profile" % (r.key, c.name)
        names = [e.get("name") for e in tr.get("events") or ()]
        for e in r._events:
            if e.name not in names:
                return "resource %s: event %s: not in the profile" % (r.key, e.name)
    if core._codec.binary:
        try:
            from .codec_typed import profile_table

            core._codec.res = profile_table(t)
        except Exception as e:
            return "the profile's table is malformed: %s" % e
    return ""
