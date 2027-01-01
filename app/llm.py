"""Answer generation with a circuit breaker and a grounded-output check.

Modes (CA_LLM):
  mock       offline simulator: returns a templated answer after an optional
             simulated latency (used for demos and load tests)
  anthropic  real Anthropic Messages API (needs ANTHROPIC_API_KEY)
  off        never call a model; always use the extractive answer

The generator can only *rephrase* retrieved text. Its output is rejected (and
we fall back to the extractive answer) unless it cites valid sources and every
number in it appears in those sources.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
import urllib.request


class LLMUnavailable(Exception):
    pass


class Breaker:
    def __init__(self, threshold: int, cooldown_s: float, clock=time.monotonic):
        self.threshold, self.cooldown, self.clock = threshold, cooldown_s, clock
        self.failures = 0
        self.opened_at: float | None = None
        self.trips = 0

    def allow(self) -> bool:
        if self.opened_at is None:
            return True
        if self.clock() - self.opened_at >= self.cooldown:  # half-open: let a probe through
            return True
        return False

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        return "half-open" if self.clock() - self.opened_at >= self.cooldown else "open"

    def success(self):
        self.failures, self.opened_at = 0, None

    def failure(self):
        self.failures += 1
        if self.failures >= self.threshold:
            if self.opened_at is None:
                self.trips += 1
            self.opened_at = self.clock()


_NUM = re.compile(r"\d[\d,./:-]*\d|\d")


def grounded(answer: str, sources_text: str, n_sources: int) -> bool:
    """Every [n] marker valid, at least one present, every number traceable to the sources."""
    markers = [int(m) for m in re.findall(r"\[(\d+)\]", answer)]
    if not markers or any(m < 1 or m > n_sources for m in markers):
        return False
    body = re.sub(r"\[\d+\]", "", answer)
    src = sources_text.replace(",", "")
    return all(n.replace(",", "") in src for n in _NUM.findall(body))


class LLMService:
    def __init__(self, settings, chaos):
        self.s, self.chaos = settings, chaos
        self.breaker = Breaker(settings.breaker_threshold, settings.breaker_cooldown_s)
        self.sem = asyncio.Semaphore(settings.llm_concurrency)
        self.calls = self.failures = self.rejected = self.skipped = 0

    @property
    def enabled(self) -> bool:
        return self.s.llm_mode != "off"

    async def compose(self, question: str, sources: list[dict], draft: str):
        """Returns (text, mode, ) where mode in generated | extractive | insufficient."""
        if not self.enabled:
            return draft, "extractive"
        if self.chaos.llm or not self.breaker.allow():
            self.skipped += 1
            return draft, "extractive"
        self.calls += 1
        try:
            text = await asyncio.wait_for(self._generate(question, sources, draft), self.s.llm_timeout_s)
        except Exception:
            self.failures += 1
            self.breaker.failure()
            return draft, "extractive"
        self.breaker.success()
        if text.strip().upper().startswith("INSUFFICIENT"):
            return "", "insufficient"
        joined = " ".join(s["text"] for s in sources)
        if not grounded(text, joined, len(sources)):
            self.rejected += 1
            return draft, "extractive"
        return text.strip(), "generated"

    async def _generate(self, question, sources, draft) -> str:
        async with self.sem:
            if self.s.llm_mode == "mock":
                if self.s.llm_mock_latency_ms:
                    await asyncio.sleep(self.s.llm_mock_latency_ms / 1000)
                return draft  # simulator: pretend generation, keep it grounded
            if self.s.llm_mode == "anthropic":
                return await asyncio.to_thread(self._anthropic, question, sources)
            raise LLMUnavailable(f"unknown llm mode {self.s.llm_mode}")

    def _anthropic(self, question: str, sources: list[dict]) -> str:
        key = os.getenv("ANTHROPIC_API_KEY")
        if not key:
            raise LLMUnavailable("ANTHROPIC_API_KEY not set")
        system = (
            "You are CampusAssist, a university helpdesk assistant. Answer ONLY from the numbered sources. "
            "Be concise (max 90 words) and cite every claim as [n]. If the sources do not contain the answer, "
            "reply exactly: INSUFFICIENT. Never decide eligibility, approvals, waivers or disciplinary outcomes."
        )
        src = "\n".join(
            f"[{s['n']}] {s['title']} (v{s['version']}, effective {s['effective_from']}): {s['text']}" for s in sources
        )
        body = json.dumps({
            "model": self.s.llm_model, "max_tokens": 300, "system": system,
            "messages": [{"role": "user", "content": f"Question: {question}\n\nSources:\n{src}"}],
        }).encode()
        req = urllib.request.Request(
            "https://api.anthropic.com/v1/messages", data=body, method="POST",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=self.s.llm_timeout_s) as r:
            data = json.loads(r.read())
        return "".join(b.get("text", "") for b in data.get("content", []))

    def status(self) -> dict:
        return {
            "mode": self.s.llm_mode, "breaker": self.breaker.state, "breaker_trips": self.breaker.trips,
            "calls": self.calls, "failures": self.failures, "rejected_ungrounded": self.rejected,
            "skipped_fallback": self.skipped,
        }
