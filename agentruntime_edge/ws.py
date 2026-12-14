# AgentRuntime Edge for MicroPython - a minimal WebSocket client (RFC 6455) on asyncio streams.
# SPDX-License-Identifier: MIT
#
# Client side only: the opening handshake with extra request headers (Authorization), masked text and binary frames,
# ping/pong and close control frames, fragment reassembly and a receive size cap. Runs on MicroPython and CPython
# asyncio.
import asyncio
import binascii
import socket  # noqa: F401 - asyncio.open_connection() imports socket on every call; already loaded, that is a
# sys.modules hit instead of a sys.path search on the file system (seconds per connection on a slow or busy one)

try:
    from os import urandom
except ImportError:  # pragma: no cover
    urandom = None

try:
    import hashlib
except ImportError:  # pragma: no cover
    hashlib = None

_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0, 1, 2, 8, 9, 10


class HandshakeError(Exception):
    """The server answered the upgrade with an HTTP status other than 101 (401, 503, ...)."""

    def __init__(self, status, retry_after=None):
        super().__init__("HTTP %d" % status)
        self.status = status
        self.retry_after = retry_after  # seconds, from a Retry-After header (a draining router's 503)


class ClosedError(Exception):
    """The connection is closed (close frame, end of stream or a protocol error)."""


def _random(n):
    if urandom is not None:
        return urandom(n)
    import random

    return bytes(random.getrandbits(8) for _ in range(n))


def _mask(payload, mask):
    # XOR with the 4-byte mask, done as one big-integer operation (fast in C on both MicroPython and CPython).
    n = len(payload)
    if n == 0:
        return b""
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")


def encode_frame(opcode, payload, mask=None):
    """One final client frame, masked (clients must mask every frame)."""
    n = len(payload)
    if n < 126:
        hdr = bytes((0x80 | opcode, 0x80 | n))
    elif n < 65536:
        hdr = bytes((0x80 | opcode, 0x80 | 126, n >> 8, n & 0xFF))
    else:
        hdr = bytes((0x80 | opcode, 0x80 | 127)) + n.to_bytes(8, "big")
    if mask is None:
        mask = _random(4)
    return hdr + mask + _mask(payload, mask)


def accept_key(key):
    if hashlib is None or not hasattr(hashlib, "sha1"):
        return None
    return binascii.b2a_base64(hashlib.sha1(key + _GUID).digest()).strip()


async def connect(host, port, path, headers=(), ssl=None, max_size=16384):
    """Opens the connection and does the opening handshake. Raises HandshakeError on a refused upgrade."""
    if ssl is not None:
        reader, writer = await asyncio.open_connection(host, port, ssl=ssl, server_hostname=host)
    else:
        reader, writer = await asyncio.open_connection(host, port)
    ws = WebSocket(reader, writer, max_size)
    try:
        key = binascii.b2a_base64(_random(16)).strip()
        default_port = 443 if ssl is not None else 80
        host_header = host if port == default_port else "%s:%d" % (host, port)
        req = (
            "GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n" % (path, host_header, key.decode())
        )
        for name, value in headers:
            req += "%s: %s\r\n" % (name, value)
        writer.write((req + "\r\n").encode())
        await writer.drain()
        line = await reader.readline()
        parts = line.split()
        if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
            raise ClosedError("not an HTTP response")
        status = int(parts[1])
        accept = None
        retry_after = None
        for _ in range(100):
            h = await reader.readline()
            if not h or h == b"\r\n" or h == b"\n":
                break
            i = h.find(b":")
            if i > 0:
                name = h[:i].strip().lower()
                if name == b"sec-websocket-accept":
                    accept = h[i + 1 :].strip()
                elif name == b"retry-after":
                    try:
                        retry_after = int(h[i + 1 :].strip())
                    except ValueError:
                        pass
        if status != 101:
            raise HandshakeError(status, retry_after)
        want = accept_key(key)
        if want is not None and accept != want:
            raise ClosedError("bad Sec-WebSocket-Accept")
    except BaseException:
        ws.close()
        raise
    return ws


class WebSocket:
    def __init__(self, reader, writer, max_size=16384):
        self.r = reader
        self.w = writer
        self.max_size = max_size
        self.closed = False
        self.dropped = 0  # incoming messages over max_size that were skipped
        self.wake = asyncio.Event()  # set when there is something to write

    def _write(self, data):
        if self.closed:
            return False
        try:
            self.w.write(data)
        except Exception:
            return False
        self.wake.set()
        return True

    def send_text(self, text):
        """Queues one text message (written by the connection's writer task). Returns False when closed."""
        return self._write(encode_frame(OP_TEXT, text.encode() if isinstance(text, str) else text))

    def send(self, data):
        """Queues one message: a text message for str (JSON frames), a binary message for bytes (compact frames)."""
        if isinstance(data, str):
            return self._write(encode_frame(OP_TEXT, data.encode()))
        return self._write(encode_frame(OP_BINARY, data))

    async def drain(self):
        await self.w.drain()

    async def recv(self):
        """Returns the next message: a text message as str, a binary message as bytes, or None for a message that
        was skipped (text that is not UTF-8, or over max_size). Answers pings. Raises ClosedError when the connection
        ends."""
        r = self.r
        parts = []
        total = 0
        skipping = False
        msg_op = None
        while True:
            h = await _read(r, 2)
            b0, b1 = h[0], h[1]
            fin = b0 & 0x80
            op = b0 & 0x0F
            n = b1 & 0x7F
            if n == 126:
                n = int.from_bytes(await _read(r, 2), "big")
            elif n == 127:
                n = int.from_bytes(await _read(r, 8), "big")
            mask = await _read(r, 4) if b1 & 0x80 else None
            if op >= 8:
                if n > 125 or not fin:
                    self._fail(1002)
                data = await _read(r, n) if n else b""
                if mask is not None:
                    data = _mask(data, mask)
                if op == OP_PING:
                    self._write(encode_frame(OP_PONG, data))
                elif op == OP_CLOSE:
                    if not self.closed:
                        self._write(encode_frame(OP_CLOSE, data[:2]))
                    raise ClosedError("closed by the server")
                continue
            if op == OP_CONT:
                if msg_op is None:
                    self._fail(1002)
            elif op in (OP_TEXT, OP_BINARY):
                if msg_op is not None:
                    self._fail(1002)
                msg_op = op
            else:
                self._fail(1002)
            total += n
            if skipping or total > self.max_size:
                skipping = True
                await _skip(r, n)
            elif n:
                data = await _read(r, n)
                parts.append(_mask(data, mask) if mask is not None else data)
            if fin:
                break
        if skipping:
            self.dropped += 1
            return None
        data = parts[0] if len(parts) == 1 else b"".join(parts)
        if msg_op == OP_BINARY:
            return bytes(data)
        try:
            return data.decode()
        except Exception:
            return None

    def _fail(self, code):
        self._write(encode_frame(OP_CLOSE, code.to_bytes(2, "big")))
        raise ClosedError("protocol error")

    def close(self):
        if self.closed:
            return
        self.closed = True
        self.wake.set()
        try:
            self.w.close()
        except Exception:
            pass
        s = getattr(self.w, "s", None)  # MicroPython: Stream.close() is a no-op; close the socket itself
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


async def _read(r, n):
    try:
        data = await r.readexactly(n)
    except Exception as e:
        raise ClosedError(str(e) or "read failed")
    if len(data) != n:
        raise ClosedError("end of stream")
    return data


async def _skip(r, n):
    while n > 0:
        k = 512 if n > 512 else n
        await _read(r, k)
        n -= k
