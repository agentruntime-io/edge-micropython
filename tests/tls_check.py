# Checks the TLS path against the real router, without an endpoint secret:
#   1. Edge with the pinned roots and a dummy key: the TLS handshake must succeed and the router must refuse the key
#      (HTTP 401), which proves the certificate chain verified against the pinned roots.
#   2. The same with an unrelated root pinned (--other-ca file.pem): the handshake must fail.
#   3. The router's address with a different host name (the IP): the handshake must fail (host name check).
# Needs internet access. Runs on the MicroPython unix port and on CPython:
#   micropython tests/tls_check.py [--other-ca ca.pem]
import sys

sys.path.insert(0, ".")

import asyncio
import socket

from agentruntime_edge import Edge, UNAUTHORIZED, ws, tls

HOST = "router.agentruntime.io"
DUMMY_KEY = "are_ep_tls_check_not_a_real_key"


def arg(name):
    a = sys.argv
    for i in range(len(a) - 1):
        if a[i] == name:
            return a[i + 1]
    return None


async def edge_refused():
    edge = Edge(DUMMY_KEY)
    seen = []
    edge.on_status = lambda s, d: seen.append((s, d))
    edge.log = lambda line: print("  log:", line)
    task = edge.start()
    for _ in range(300):
        if any(s == UNAUTHORIZED for s, _ in seen):
            break
        await asyncio.sleep(0.1)
    edge.stop()
    try:
        await task
    except Exception:
        pass
    print("  status:", seen)
    return any(s == UNAUTHORIZED for s, _ in seen)


async def handshake(host, ctx, server_hostname=None):
    try:
        if server_hostname is None:
            sock = await ws.connect(host, 443, "/v1/edge/connect", (("Authorization", "Bearer " + DUMMY_KEY),), ctx)
            sock.close()
            return "upgraded"
        r, w = await asyncio.open_connection(host, 443, ssl=ctx, server_hostname=server_hostname)
        w.write(b"GET /v1/edge/connect HTTP/1.1\r\nHost: %s\r\n\r\n" % HOST.encode())
        await w.drain()
        line = await r.readline()
        return "answered " + line.decode().strip()
    except ws.HandshakeError as e:
        return "HTTP %d" % e.status
    except Exception as e:
        return "failed: %s %s" % (type(e).__name__, e)


async def main():
    ok = True
    print("1. pinned roots, dummy key")
    r1 = await edge_refused()
    print("  ->", "PASS (TLS verified, key refused with 401)" if r1 else "FAIL")
    ok = ok and r1

    other = arg("--other-ca")
    if other:
        with open(other) as f:
            pem = f.read()
        print("2. an unrelated root pinned")
        r2 = await handshake(HOST, tls.context(pem))
        print("  ->", r2, "PASS" if r2.startswith("failed") else "FAIL")
        ok = ok and r2.startswith("failed")
    else:
        print("2. skipped (pass --other-ca file.pem)")

    ip = socket.getaddrinfo(HOST, 443)[0][-1]
    ip = ip[0] if isinstance(ip, tuple) else socket.inet_ntop(socket.AF_INET, ip[4:8])
    print("3. pinned roots, host name %s instead of %s" % (ip, HOST))
    r3 = await handshake(ip, tls.context(), server_hostname=ip)
    print("  ->", r3, "PASS" if r3.startswith("failed") else "FAIL")
    ok = ok and r3.startswith("failed")
    print("TLS check:", "all passed" if ok else "FAILED", "(%s)" % sys.implementation.name)
    sys.exit(0 if ok else 1)


asyncio.run(main())
