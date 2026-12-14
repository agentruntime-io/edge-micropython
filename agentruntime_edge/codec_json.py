# AgentRuntime Edge for MicroPython - the JSON codec (protocol v2 text frames), for Edge(codec="json"). Imported on
# first use: the default is the compact codec (codec_compact.py).
# SPDX-License-Identifier: MIT
import json

from .core import dumps, nesting_ok, MAX_FRAME_BYTES, PROTOCOL_VERSION


class JSON:
    """v2 frames as JSON text: dicts are serialized, text frames the core built are sent as they are. Frames go out
    as text WebSocket messages."""

    binary = False

    def set_table(self, t):
        pass  # JSON frames carry names

    def hello(self, d, caps):
        t = dumps(d)
        if caps is None:
            return t
        return t[:-1] + ',"capabilities":' + caps + "}"

    def encode(self, frame):
        return frame if isinstance(frame, str) else dumps(frame)

    def decode(self, text, log):
        """The frame as a dict, or None (logged) when it is not a v2 JSON frame."""
        if len(text) > MAX_FRAME_BYTES:
            log("frame over 64 KB ignored")
            return None
        if not nesting_ok(text):
            log("frame nested deeper than 32 levels; ignored")
            return None
        try:
            d = json.loads(text)
        except ValueError:
            log("frame is not JSON; ignored")
            return None
        if not isinstance(d, dict) or d.get("v") != PROTOCOL_VERSION:
            return None
        return d

    def check(self, kind, res, name, value):
        return ""
