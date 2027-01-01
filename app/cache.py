"""Version-aware answer cache with single-flight request coalescing.

* Key includes campus (tenant isolation) and today's date (effective-date flips
  at midnight never serve yesterday's answer).
* Every entry records which documents / topics / categories it depends on; when
  the corpus reloads, entries depending on anything that changed are dropped.
* Single-flight: if 1,000 students ask the same thing during a spike, only ONE
  computation (and at most one LLM call) runs; the rest wait for its result.
In production the dict is replaced by Redis with the same semantics.
"""
from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import dataclass


@dataclass
class Entry:
    value: object
    deps: frozenset
    expires: float


class VersionedCache:
    def __init__(self, max_entries: int = 5000, ttl: float = 900.0, clock=time.monotonic):
        self._d: OrderedDict[str, Entry] = OrderedDict()
        self._inflight: dict[str, asyncio.Future] = {}
        self.max, self.ttl, self.clock = max_entries, ttl, clock
        self.hits = self.misses = self.coalesced = self.evictions = self.invalidations = 0

    def _get(self, key):
        e = self._d.get(key)
        if e is None:
            return None
        if e.expires < self.clock():
            del self._d[key]
            return None
        self._d.move_to_end(key)
        return e

    def put(self, key, value, deps=(), ttl: float | None = None):
        self._d[key] = Entry(value, frozenset(deps), self.clock() + (ttl or self.ttl))
        self._d.move_to_end(key)
        while len(self._d) > self.max:
            self._d.popitem(last=False)
            self.evictions += 1

    def invalidate(self, changed: set) -> int:
        doomed = [k for k, e in self._d.items() if e.deps & changed]
        for k in doomed:
            del self._d[k]
        self.invalidations += len(doomed)
        return len(doomed)

    def clear(self) -> int:
        n = len(self._d)
        self._d.clear()
        return n

    def __len__(self):
        return len(self._d)

    async def get_or_compute(self, key, compute):
        """compute() -> (value, cacheable, deps, ttl). Returns (value, status)."""
        e = self._get(key)
        if e is not None:
            self.hits += 1
            return e.value, "hit"
        fut = self._inflight.get(key)
        if fut is not None:
            self.coalesced += 1
            return await asyncio.shield(fut), "coalesced"
        fut = asyncio.get_running_loop().create_future()
        self._inflight[key] = fut
        self.misses += 1
        try:
            value, cacheable, deps, ttl = await compute()
            if cacheable:
                self.put(key, value, deps, ttl)
            fut.set_result(value)
            return value, "miss"
        except asyncio.CancelledError:
            fut.cancel()
            raise
        except BaseException as ex:
            fut.set_exception(ex)
            fut.exception()  # mark as retrieved so asyncio does not warn
            raise
        finally:
            self._inflight.pop(key, None)

    def stats(self) -> dict:
        total = self.hits + self.misses + self.coalesced
        return {
            "entries": len(self._d), "hits": self.hits, "misses": self.misses,
            "coalesced": self.coalesced, "invalidations": self.invalidations,
            "evictions": self.evictions,
            "hit_ratio": round((self.hits + self.coalesced) / total, 4) if total else 0.0,
        }
