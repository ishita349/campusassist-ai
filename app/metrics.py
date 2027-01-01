"""In-process counters and latency percentiles (Prometheus/Grafana in production)."""
from __future__ import annotations

from collections import Counter, deque


class Metrics:
    def __init__(self):
        self.c: Counter = Counter()
        self.lat: deque = deque(maxlen=50000)

    def observe(self, latency_ms: float, status: str, mode: str, cache: str, tier: str):
        self.c["requests"] += 1
        self.c[f"status:{status}"] += 1
        self.c[f"mode:{mode}"] += 1
        self.c[f"cache:{cache}"] += 1
        self.c[f"tier:{tier}"] += 1
        self.lat.append(latency_ms)

    def pct(self, p: float) -> float:
        if not self.lat:
            return 0.0
        s = sorted(self.lat)
        return round(s[min(len(s) - 1, int(p / 100 * len(s)))], 2)

    def snapshot(self) -> dict:
        return {
            "counters": dict(self.c),
            "latency_ms": {"p50": self.pct(50), "p95": self.pct(95), "p99": self.pct(99), "samples": len(self.lat)},
        }
