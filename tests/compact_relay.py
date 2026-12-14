# A minimal local relay, for trying the library over a real socket in either codec (the hello picks it: binary
# compact or JSON text). It is not the platform: one connection at a time, no key check, no schema checks.
# It answers the hello with a welcome (dynamic numbering from the capability document's order, or the profile table
# of tests/vectors/compact_frames.json), answers pings, acks every event, and with --command sends set_relay once.
# Runs on CPython (and the MicroPython unix port):
#   python3 tests/compact_relay.py [--port 8793] [--heartbeat 120] [--command] [--seconds 60]
# It prints one line per frame, as JSON, and "ready" once a welcome went out.
import sys

sys.path.insert(0, ".")
sys.path.insert(0, "tests")

import asyncio
import binascii
import hashlib
import json

import relaycodec as cc
from agentruntime_edge import ws as _ws


def arg(name, default):
    a = sys.argv
    for i in range(len(a) - 1):
        if a[i] == name:
            return a[i + 1]
    return default


def server_frame(op, payload):
    n = len(payload)
    if n < 126:
        return bytes((0x80 | op, n)) + payload
    if n < 65536:
        return bytes((0x80 | op, 126)) + n.to_bytes(2, "big") + payload
    return bytes((0x80 | op, 127)) + n.to_bytes(8, "big") + payload


def key_order(text, obj):
    # The keys of obj in the order they appear in text (dynamic numbering follows the document's order).
    keys = list(obj or {})
    return sorted(keys, key=lambda k: text.find('"%s":' % k))


async def serve(reader, writer):
    heartbeat = int(arg("--heartbeat", "0"))
    send_command = "--command" in sys.argv
    line = await reader.readline()
    key = None
    while True:
        h = await reader.readline()
        if not h or h in (b"\r\n", b"\n"):
            break
        if h.lower().startswith(b"sec-websocket-key:"):
            key = h.split(b":", 1)[1].strip()
    acc = binascii.b2a_base64(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()).strip()
    writer.write(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 b"Sec-WebSocket-Accept: " + acc + b"\r\n\r\n")
    await writer.drain()
    sock = _ws.WebSocket(reader, writer, 1 << 20)
    s = cc.Session()
    text = [False]  # a JSON session (the hello was a text message)

    async def send(m):
        if text[0]:
            writer.write(server_frame(_ws.OP_TEXT, json.dumps(m).encode()))
        else:
            for f in s.encode(m):
                writer.write(server_frame(_ws.OP_BINARY, bytes(f)))
        await writer.drain()

    seq = [100]
    try:
        while True:
            msg = await sock.recv()
            if msg is None:
                continue
            if s.table is None:  # the hello: it picks the codec and gives the numbering
                if isinstance(msg, str):
                    text[0] = True
                    f = json.loads(msg)
                    doc = msg  # the document's order numbers the commands and events (spec 2.5)
                elif msg[0] != cc.OPCODES["hello"]:
                    print(json.dumps({"error": "the first frame is not a compact hello"}))
                    break
                else:
                    f = s.decode(msg)
                    doc = json.dumps(f.get("capabilities"))
                if "profile" in f:
                    with open("tests/vectors/compact_frames.json") as fh:
                        s.set_table(json.load(fh)["tables"]["profile"])
                else:
                    s.set_table(cc.dynamic_table([(r["key"], key_order(doc, r.get("commands")),
                                                   key_order(doc, r.get("events")))
                                                  for r in f["capabilities"]["resources"]]))
                print(json.dumps({"bytes": len(msg), "frame": f}))
                asked = f.get("heartbeat_s") or 120
                hb = heartbeat or min(240, max(30, asked))
                accepted = {}
                for r in s.table.by_key.values():
                    accepted[r.key] = [c[1] for c in r.cmds]
                await send({"v": 2, "type": "welcome", "endpoint_id": "ep_local", "epoch": 1, "generation": 1,
                            "heartbeat_s": hb, "queued": 0, "accepted": accepted, "pending": {},
                            "limits": {"events_per_s": 10, "event_burst": 50, "replay_per_s": 20,
                                       "replay_burst": 50, "event_window": 8}})
                print("ready")
                if send_command:
                    await send({"v": 2, "type": "command", "id": "cmd_local_relay_000001", "seq": seq[0],
                                "epoch": 1, "resource": "relay1", "command": "set_relay", "args": {"on": True},
                                "ttl_ms": 10000})
                continue
            if isinstance(msg, str) != text[0]:
                print(json.dumps({"error": "a frame of the other codec mid-session"}))
                break
            f = json.loads(msg) if text[0] else s.decode(msg)
            print(json.dumps({"bytes": len(msg), "frame": f}))
            t = f["type"]
            if t == "ping":
                await send({"v": 2, "type": "pong"})
            elif t in ("event", "events_dropped") or (t == "state" and f.get("history")):
                await send({"v": 2, "type": "event_ack", "ids": [f["id"]]})
    except _ws.ClosedError:
        pass
    finally:
        sys.stdout.flush()
        writer.close()


async def main():
    port = int(arg("--port", "8793"))
    seconds = int(arg("--seconds", "60"))
    srv = await asyncio.start_server(serve, "127.0.0.1", port)
    print("listening on 127.0.0.1:%d" % port)
    sys.stdout.flush()
    await asyncio.sleep(seconds)
    srv.close()


asyncio.run(main())
