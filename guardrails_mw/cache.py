"""Remember tool exchanges that already passed, so a growing history is not re-judged."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict


class PassCache:
    """Only passes are stored. Anything unseen, expired or denied is checked again, so a miss
    costs latency and never skips a check. The key covers the exact request sent to the server."""

    def __init__(self, ttl_s: float, max_entries: int = 4096, clock=time.monotonic):
        self.ttl_s, self.max_entries, self.clock = ttl_s, max_entries, clock
        self._items: OrderedDict[str, float] = OrderedDict()
        self._lock = threading.Lock()

    @staticmethod
    def key(url: str, payload: dict) -> str:
        return hashlib.sha256(json.dumps([url, payload], sort_keys=True).encode()).hexdigest()

    def hit(self, key: str) -> bool:
        with self._lock:
            expires = self._items.get(key)
            if expires is None or expires <= self.clock():
                self._items.pop(key, None)
                return False
            self._items.move_to_end(key)
            return True

    def add(self, key: str) -> None:
        if self.ttl_s <= 0:
            return
        with self._lock:
            self._items[key] = self.clock() + self.ttl_s
            self._items.move_to_end(key)
            while len(self._items) > self.max_entries:
                self._items.popitem(last=False)
