"""Detect that mounted files (certificates, keys) were replaced, so they can be reloaded."""
from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable

Stamp = tuple[tuple[int, int, int], ...]


class Watch:
    """`changed()` is called on hot paths (every RPC, every TLS handshake), so the files are
    looked at no more than once per `min_interval_s`."""

    def __init__(self, *paths: str, min_interval_s: float = 1.0, clock: Callable[[], float] = time.monotonic):
        self.paths = paths
        self.min_interval_s = min_interval_s
        self.clock = clock
        self._lock = threading.Lock()
        self._seen = self._stamp()
        self._checked_at = clock()

    def _stamp(self) -> Stamp | None:
        try:  # stat follows the symlink swap Kubernetes uses to update mounted volumes
            return tuple((st.st_mtime_ns, st.st_ino, st.st_size) for st in map(os.stat, self.paths))
        except OSError:
            return None

    def changed(self) -> bool:
        """True once after the files change. A missing file is not a change."""
        with self._lock:
            now = self.clock()
            if now - self._checked_at < self.min_interval_s:
                return False
            self._checked_at = now
            stamp = self._stamp()
            if stamp is None or stamp == self._seen:
                return False
            self._seen = stamp
            return True
