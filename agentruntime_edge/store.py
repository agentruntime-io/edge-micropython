# AgentRuntime Edge for MicroPython - where the command journal and the event outbox are kept.
# SPDX-License-Identifier: MIT
#
# A store keeps a few small named text records across restarts: the journal header ("jh"), journal slots ("j0"...),
# outbox slots ("o0"...) and the boot counter ("boot"). FileStore keeps them as files in a directory on the board's
# file system (littlefs on ESP32 and rp2, any directory on the unix port); every write goes to a temporary file that is
# then renamed over the record, so a power cut leaves either the old record or the new one. MemoryStore (in core.py,
# also importable from here) keeps them in RAM: it is not persistent, so a board using it announces no journal and no
# persistent outbox. This module is imported on first use (a store path or FileStore).
import os

_replace = getattr(os, "replace", os.rename)  # CPython on Windows: rename does not overwrite


from .core import MemoryStore  # noqa: F401 - kept here too for older imports


class FileStore:
    """Records as files in `path` (made when missing). Writes are a temporary file plus a rename."""

    persistent = True

    def __init__(self, path="/edge"):
        self.path = path.rstrip("/") or "/"

    def open(self):
        p = "/" if self.path.startswith("/") else ""
        for part in self.path.split("/"):
            if not part:
                continue
            p = p + part if p in ("", "/") else p + "/" + part
            try:
                os.mkdir(p)
            except OSError:
                pass
        try:
            os.listdir(self.path)
            return True
        except OSError:
            return False

    def _p(self, name):
        return self.path + "/" + name

    def read(self, name):
        try:
            with open(self._p(name)) as f:
                return f.read()
        except OSError:
            return None

    def write(self, name, text):
        tmp = self._p(name + ".t")
        try:
            with open(tmp, "w") as f:
                f.write(text)
            _replace(tmp, self._p(name))
            return True
        except OSError:
            try:
                os.remove(tmp)
            except OSError:
                pass
            return False

    def remove(self, name):
        try:
            os.remove(self._p(name))
        except OSError:
            pass
        return self.read(name) is None

    def names(self):
        try:
            return [n for n in os.listdir(self.path) if not n.endswith(".t")]
        except OSError:
            return []

    def wipe(self):
        ok = True
        try:
            for n in os.listdir(self.path):
                try:
                    os.remove(self._p(n))
                except OSError:
                    ok = False
        except OSError:
            pass
        return ok
