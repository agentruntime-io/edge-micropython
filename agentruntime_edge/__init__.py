# AgentRuntime Edge for MicroPython: connect a board to AgentRuntime over one outbound TLS WebSocket.
# SPDX-License-Identifier: MIT
from .core import (
    VERSION,
    Resource,
    backoff_delay_ms,
    valid_name,
    CONNECTING,
    CONNECTED,
    READY,
    DISCONNECTED,
    UNAUTHORIZED,
    UNAVAILABLE,
    REVOKED,
    INVALID_CAPABILITIES,
    SERVER_ERROR,
    PERSISTED,
    BUFFERED_VOLATILE,
    REJECTED_CAPACITY,
    REJECTED_BUDGET,
    REJECTED_SIZE,
    STORAGE_FAILED,
    REJECTED_RATE,
    NOT_ACCEPTED,
    ok,
    MemoryStore,
)
from .edge import Edge

__version__ = VERSION


def __getattr__(name):
    # FileStore on first use, so a board with store=False never loads store.py.
    if name == "FileStore":
        from .store import FileStore

        return FileStore
    # MicroPython asks here before it imports a submodule named in "from agentruntime_edge import tls".
    if name[:2] == "__":
        raise AttributeError(name)
    try:
        return __import__(__name__ + "." + name, None, None, (name,))
    except ImportError:
        raise AttributeError(name)
