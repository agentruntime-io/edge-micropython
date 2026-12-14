# AgentRuntime Edge for MicroPython - the connection: one asyncio task that connects, reconnects and runs the core.
# SPDX-License-Identifier: MIT
import asyncio

from . import core
from .core import Core, ticks_ms, ticks_diff
from . import ws as _ws

try:
    _sleep_ms = asyncio.sleep_ms  # MicroPython
except AttributeError:  # CPython

    async def _sleep_ms(ms):
        await asyncio.sleep(ms / 1000)


try:
    _wait_for_ms = asyncio.wait_for_ms
except AttributeError:

    async def _wait_for_ms(aw, ms):
        return await asyncio.wait_for(aw, ms / 1000)


_SERVICE_MS = 50  # how often queued commands, desired state, state and timers are looked at


class Edge(Core):
    """An AgentRuntime Edge endpoint: one outbound WebSocket to the platform for all its device resources.

        edge = Edge("are_ep_...")                  # router.agentruntime.io:443, TLS with pinned roots
        relay = edge.device("relay1", "Living room switch")
        ...
        asyncio.run(edge.run())                    # connect, reconnect, heartbeat, commands, state

    tls=False and a host/port are for the local conformance server only. cadata replaces the pinned roots (PEM).
    max_frame is the largest incoming WebSocket message kept (16 KB by default); larger ones are skipped.

    codec "compact" (the default: binary frames, five to ten times smaller than JSON) or "json" (text frames,
    protocol v2 JSON). profile=(number, version, hash) with table={...} announces a published device profile instead
    of the capability document (see README, "Profiles"). heartbeat_s asks for the heartbeat (0: the router's default,
    120 s; it applies 30-240): the board pings after that long without a frame and reconnects 30 s later. max_rx is
    the largest frame body the board accepts (4096 with the compact codec; max_frame with JSON).

    store keeps the command journal, the persistent event records and the boot counter: a directory path or a
    FileStore. The default is "/edge" on the board's file system (littlefs on ESP32 and Pico W); on the unix port and
    CPython it is RAM only unless a directory is given. store=False keeps nothing across restarts (no journal: the
    platform then refuses journal-tracked commands unless an admin accepts a weaker guarantee).
    journal_slots (4-64, default 16), outbox_ram (records, default 32), outbox_ram_bytes (default 8 KB) and
    outbox_persistent (records, default 64) size the journal and the outbox.
    """

    def __init__(self, key, host="router.agentruntime.io", port=443, path="/v1/edge/connect", tls=True, cadata=None,
                 fw=None, max_frame=core.RECEIVE_CAP_BYTES, store=None, journal_slots=core.JOURNAL_SLOTS,
                 outbox_ram=core.OUTBOX_RAM_RECORDS, outbox_ram_bytes=core.OUTBOX_RAM_BYTES,
                 outbox_persistent=core.OUTBOX_PERSISTENT_RECORDS, codec="compact", profile=None, table=None,
                 heartbeat_s=0, max_rx=None):
        if store is None:
            import sys

            store = None if sys.platform in ("linux", "darwin", "win32", "cygwin") else "/edge"
        elif store is False:
            store = None
        if max_rx is None and codec == "json":
            max_rx = min(max_frame, 65535)
        Core.__init__(self, key, host, port, path, fw, store, journal_slots, outbox_ram, outbox_ram_bytes,
                      outbox_persistent, codec, profile, table, heartbeat_s, max_rx)
        self._tls = tls
        self._cadata = cadata
        self._max_frame = max_frame
        self._ws = None
        self._ssl = None
        self._task = None

    def start(self):
        """Runs the connection in a background task and returns it."""
        self._task = asyncio.create_task(self.run())
        return self._task

    def stop(self):
        """Stops and closes the connection; run() returns."""
        self._close_transport()
        self._queue = []
        self._phase = core._IDLE

    async def run(self):
        """Connects and keeps the connection until stop(), a "revoked" close or invalid declarations. After
        "revoked", call set_key() with a new key and run() again."""
        if not self._key:
            self.last_error = "no_key"
            return
        self._begin()
        await self._resolve()  # interrupted journal-tracked commands, once per start (on_interrupted)
        while True:
            if self._phase == core._WAITING:
                while self._phase == core._WAITING:
                    left = self._wait_ms - ticks_diff(ticks_ms(), self._phase_at)
                    if left <= 0:
                        break
                    if self._queue:
                        await self._service()  # commands received before a drop still run (their epoch is current)
                        continue
                    await _sleep_ms(left if left < 200 else 200)  # short naps, so stop() and set_key() take effect
                if self._phase != core._WAITING:
                    continue
                if not self._start_attempt():
                    continue
                await self._connection()
            else:
                return  # stop(), invalid declarations, or "revoked" (call set_key() with a new key, then run())

    async def _connection(self):
        if self._tls:
            from . import tls

            if not tls.clock_set():
                tls.ensure_clock(self.log)  # certificate dates are checked on ESP32 and Pico W builds
            if self._ssl is None:
                try:
                    self._ssl = tls.context(self._cadata)
                except Exception as e:
                    self._logf("TLS setup failed: %s", e)
                    self._on_disconnect(0)
                    return
        headers = (("Authorization", "Bearer " + self._key),)
        try:
            sock = await _wait_for_ms(
                _ws.connect(self._host, self._port, self._path, headers, self._ssl if self._tls else None,
                            self._max_frame),
                core.CONNECT_TIMEOUT_MS,
            )
        except _ws.HandshakeError as e:
            self._logf("refused: HTTP %d", e.status)
            self._on_disconnect(e.status, e.retry_after)
            return
        except Exception as e:
            self._logf("connect failed: %s", _describe(e))
            self._on_disconnect(0)
            return
        if self._phase != core._CONNECTING:  # stop() or set_key() while connecting
            sock.close()
            return
        self._ws = sock
        reader = asyncio.create_task(self._reader(sock))
        writer = asyncio.create_task(self._writer(sock))
        try:
            if self._on_open(sock.send):
                while self._ws is sock and self._phase in (core._HELLO, core._READY):
                    await self._service()
                    self._tick()
                    if self._ws is not sock:
                        break
                    await _sleep_ms(_SERVICE_MS)
        finally:
            for t in (reader, writer):
                try:
                    t.cancel()
                except Exception:
                    pass
            sock.close()
            if self._ws is sock:
                self._ws = None
                self._on_disconnect(0)
            await _sleep_ms(0)

    async def _reader(self, sock):
        try:
            while self._ws is sock:
                msg = await sock.recv()
                if msg is None:
                    if sock.dropped:
                        self._logf("incoming message over %d bytes skipped", self._max_frame)
                        sock.dropped = 0
                    continue
                self._on_message(msg)
        except Exception as e:
            if self._ws is sock:
                self._logf("connection lost: %s", _describe(e))
                self._ws = None
                sock.close()
                self._on_disconnect(0)

    async def _writer(self, sock):
        try:
            while self._ws is sock:
                await sock.wake.wait()
                sock.wake.clear()
                if sock.closed:
                    return
                await sock.drain()
        except Exception as e:
            if self._ws is sock:
                self._logf("write failed: %s", _describe(e))
                self._ws = None
                sock.close()
                self._on_disconnect(0)

    def _close_transport(self):
        sock = self._ws
        self._ws = None
        self._tx = None
        if sock is not None:
            sock.close()


def _describe(e):
    s = str(e)
    return "%s %s" % (type(e).__name__, s) if s else type(e).__name__
