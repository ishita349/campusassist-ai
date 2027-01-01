"""The CampusAssist answer pipeline.

question -> PII-safe -> guardrail -> cache (campus + date + canonical query)
         -> version-aware retrieval -> freshness / conflict / confidence checks
         -> grounded answer (LLM or extractive) with citations
         -> otherwise: outdated | conflict | insufficient | restricted -> route to a human office
         -> audit record (hash-chained, per campus)

Degradation ladder (each tier still serves the student):
  0 full       retrieval + generated answer
  1 extractive LLM down / slow / breaker open: quote the approved text directly
  2 links      retrieval down: verified static links + office contacts
  3 ticket     dispatch down: ticket is persisted, student gets an id, retries run later
"""
from __future__ import annotations

import asyncio
import copy
import datetime as dt
import json
import re
import time
import uuid
from pathlib import Path

from .audit import AuditLog, redact, student_hash
from .cache import VersionedCache
from .corpus import Corpus
from .guard import LABELS, check as guard_check
from .index import Index
from .llm import LLMService
from .metrics import Metrics
from .router import Router
from .settings import Settings
from .textproc import tokenize

_SENT = re.compile(r"(?<=[.!?])\s+")


class RetrievalDown(Exception):
    pass


class Chaos:
    """Failure-injection switches used by the demo UI, tests and load test."""

    def __init__(self):
        self.llm = self.retrieval = self.router = False

    def as_dict(self):
        return {"llm": self.llm, "retrieval": self.retrieval, "router": self.router}


def _sentences(text: str) -> list[str]:
    out = []
    for line in text.split("\n"):
        line = line.strip().lstrip("-*• ").strip()
        if line:
            out += [s.strip() for s in _SENT.split(line) if s.strip()]
    return out


class Engine:
    def __init__(self, settings: Settings | None = None):
        self.s = settings or Settings()
        self.chaos = Chaos()
        self.corpus = Corpus(self.s.data_dir)
        self.corpus.load()
        self.index = Index(self.corpus.docs)
        self.cache = VersionedCache(self.s.cache_max_entries, self.s.cache_ttl_s)
        self.llm = LLMService(self.s, self.chaos)
        self.router = Router(self.s, self.chaos)
        self.audit = AuditLog(self.s.log_dir)
        self.metrics = Metrics()
        d = Path(self.s.data_dir)
        self.fallback = json.loads((d / "fallback_links.json").read_text())
        self.seed = json.loads((d / "faq_seed.json").read_text())["questions"]

    # ------------------------------------------------------------------
    def today(self) -> dt.date:
        return self.s.get_today()

    def reload(self) -> dict:
        changed = self.corpus.load()
        inv = 0
        if changed:
            self.index = Index(self.corpus.docs)
            inv = self.cache.invalidate(changed)
        return {"changed": sorted(changed), "cache_entries_invalidated": inv, "epoch": self.corpus.epoch}

    async def prewarm(self) -> int:
        n = 0
        for item in self.seed:
            if item["campus"] in self.s.campuses:
                terms = tokenize(item["q"])
                await self._cached(item["campus"], terms, item["q"], self.today())
                n += 1
        return n

    # ------------------------------------------------------------------
    async def ask(self, campus: str, question: str, student_ref: str = "anonymous") -> dict:
        t0 = time.perf_counter()
        rid = uuid.uuid4().hex[:12]
        today = self.today()
        q = " ".join(question.split())[:500]
        q_terms = tokenize(q)
        guard = guard_check(q)
        cache_status, tier = "bypass", "full"
        try:
            if guard:
                core = self._restricted(campus, q_terms, guard, today)
            elif not q_terms:
                core = self._core("insufficient", "Please tell me a bit more about what you need.", [], 0.0, "none", route=True)
            else:
                core, cache_status = await self._cached(campus, q_terms, q, today)
                core = copy.deepcopy(core)
        except Exception as e:
            core, tier = self._degraded(campus, q_terms), "links"
            self.metrics.c["internal_errors" if not isinstance(e, RetrievalDown) else "retrieval_down"] += 1
        if core["status"] == "answered" and core["mode"] == "extractive" and self.llm.enabled and tier == "full":
            tier = "extractive"  # LLM skipped/failed: still a grounded, cited answer

        ticket, next_step = None, None
        if core.pop("route", False):
            try:
                ticket = self._route(campus, q, q_terms, student_ref, core, guard, today)
                next_step = (f"I've sent this to the {ticket['department_name']} (ticket {ticket['id']}). "
                             f"Expect a reply within about {ticket['sla_hours']} hours at {ticket['contact']['email']}.")
            except Exception:
                self.metrics.c["ticket_errors"] += 1
                next_step = "I couldn't log a ticket just now. Please contact the helpdesk directly."
                ticket = None
        elif core["status"] == "degraded":
            c = core.pop("contact")
            next_step = f"Need a person? Central Helpdesk: {c['email']} ({c['hours']})."

        latency = round((time.perf_counter() - t0) * 1000, 2)
        resp = {
            "request_id": rid, "campus": campus, "status": core["status"], "answer": core["answer"],
            "next_step": next_step, "citations": core["citations"], "links": core.get("links", []),
            "confidence": core["confidence"], "mode": core["mode"], "cache": cache_status, "tier": tier,
            "ticket": ticket, "as_of": today.isoformat(), "latency_ms": latency,
        }
        self.audit.write(campus, {
            "type": "ask", "request_id": rid, "student": student_hash(self.s.audit_salt, campus, student_ref),
            "question": redact(q), "status": core["status"], "guard": guard, "mode": core["mode"], "cache": cache_status,
            "tier": tier, "confidence": core["confidence"],
            "docs": [[c["doc_id"], c["version"]] for c in core["citations"]],
            "ticket": ticket["id"] if ticket else None, "latency_ms": latency, "as_of": today.isoformat(),
        })
        self.metrics.observe(latency, core["status"], core["mode"], cache_status, tier)
        return resp

    # ------------------------------------------------------------------
    async def _cached(self, campus, q_terms, q, today):
        if not self.s.cache_enabled:  # baseline for load-test comparison only
            core, _, _, _ = await self._resolve(campus, q_terms, q, today)
            return core, "bypass"
        key = f"{campus}|{today.isoformat()}|{' '.join(sorted(set(q_terms)))}"
        return await self.cache.get_or_compute(key, lambda: self._resolve(campus, q_terms, q, today))

    async def _resolve(self, campus, q_terms, q, today):
        epoch = self.corpus.epoch
        core = self._retrieve(campus, q_terms, today)
        ttl = None
        if core["status"] == "answered":
            sources = core.pop("_sources")
            text, mode = await self.llm.compose(q, sources, core["answer"])
            if mode == "insufficient":
                core = self._core("insufficient", "The approved documents don't clearly answer this, so I won't guess.", [], core["confidence"], "none", route=True)
            else:
                core["answer"], core["mode"] = text, mode
                ttl = self.s.fallback_cache_ttl_s if mode == "extractive" and self.llm.enabled else None
        core.pop("_sources", None)
        cacheable = core["status"] == "answered" and self.corpus.epoch == epoch
        return core, cacheable, core.pop("_deps", set()), ttl

    # ---- retrieval & decision -----------------------------------------
    def _retrieve(self, campus, q_terms, today) -> dict:
        if self.chaos.retrieval:
            raise RetrievalDown()
        st = self.corpus.states(campus, today)
        idx = self.index
        hv = idx.search(q_terms, lambda c: st.get(c.doc_key) == "active", k=6)
        hs = idx.search(q_terms, lambda c: st.get(c.doc_key) in ("expired", "not_yet_effective"), k=2)
        cov_v = idx.coverage(q_terms, hv[0][1]) if hv else 0.0
        cov_s = idx.coverage(q_terms, hs[0][1]) if hs else 0.0
        good_v = bool(hv) and cov_v >= self.s.min_coverage and hv[0][0] >= self.s.min_score

        if (not good_v and hs and cov_s >= self.s.min_coverage) or (good_v and hs and cov_s >= self.s.min_coverage and cov_s - cov_v >= 0.25):
            d = self.corpus.get(hs[0][1].doc_key)
            when = f"expired on {d.effective_to:%d %B %Y}" if st[d.key] == "expired" else f"takes effect on {d.effective_from:%d %B %Y}"
            ans = (f"The most recent document I have on this is “{d.title}” (v{d.version}), which {when}, "
                   f"so I can't confirm current details from it.")
            return self._core("outdated", ans, [self._cite(1, d, hs[0][1])], cov_s, "none", route=True,
                              dept_hint=d.owner_dept, deps={d.doc_id, d.topic})
        if not good_v:
            return self._core("insufficient", "I couldn't find this in the approved university documents, so I won't guess.", [], cov_v, "none", route=True)

        top_s, top = hv[0]
        d0 = self.corpus.get(top.doc_key)
        conflict_ids = self.corpus.conflicts(campus, today).get(d0.topic) if d0.topic else None
        if conflict_ids:
            parts, cites, deps = [], [], set()
            for n, did in enumerate(conflict_ids, 1):
                best = idx.search(q_terms, lambda c, did=did: c.doc_id == did and st.get(c.doc_key) == "active", k=1)
                c = best[0][1] if best else next(x for x in idx.chunks if x.doc_id == did)
                d = self.corpus.get(c.doc_key)
                parts.append(f"{self._extract(q_terms, c)} [{n}]")
                cites.append(self._cite(n, d, c))
                deps |= {d.doc_id, d.topic}
            ans = "Two approved documents give different guidance on this, so I can't give one definitive answer. " + " ".join(parts)
            return self._core("conflict", ans, cites, cov_v, "extractive", route=True, dept_hint=d0.owner_dept, deps=deps)

        picks = [top]
        for s, c in hv[1:]:
            if c.doc_key == top.doc_key and s >= 0.65 * top_s:
                picks.append(c)
                break
        for s, c in hv[1:]:
            if c.doc_key != top.doc_key and s >= 0.75 * top_s and idx.coverage(q_terms, c) >= self.s.min_coverage:
                picks.append(c)
                break
        groups: dict[tuple, list] = {}
        for c in picks:
            groups.setdefault(c.doc_key, []).append(c)
        parts, cites, sources, deps = [], [], [], set()
        for n, (key, cs) in enumerate(groups.items(), 1):
            d = self.corpus.get(key)
            text = " ".join(self._extract(q_terms, c, n=3 if i == 0 else 2) for i, c in enumerate(cs))
            parts.append(f"{text} [{n}]")
            cites.append(self._cite(n, d, cs[0]))
            sources.append({"n": n, "title": d.title, "version": d.version, "effective_from": d.effective_from.isoformat(),
                            "text": " ".join(" ".join(_sentences(c.text)) for c in cs)})
            deps |= {d.doc_id, d.topic, f"cat:{d.category}"}
        core = self._core("answered", " ".join(parts), cites, cov_v, "extractive", dept_hint=d0.owner_dept, deps=deps)
        core["_sources"] = sources
        return core

    def _restricted(self, campus, q_terms, guard, today) -> dict:
        ref, cites, hint = "", [], None
        try:
            r = self._retrieve(campus, q_terms, today)
            if r["status"] == "answered":
                ref, cites, hint = " For reference, the published guidance says: " + r["answer"], r["citations"], r["dept_hint"]
        except Exception:
            pass  # retrieval is optional for a restricted reply
        dept = self.router.classify(q_terms, hint, guard)[0]
        ans = (f"I can't decide {LABELS[guard]}. Only the {self.router.depts[dept]['name']} can, "
               f"based on your records and the official rules.{ref}")
        return self._core("restricted", ans, cites, 1.0, "extractive", route=True, dept_hint=hint)

    def _degraded(self, campus, q_terms) -> dict:
        best, bs = None, 0
        for name, c in self.fallback["categories"].items():
            s = len({t for k in c["keywords"] for t in tokenize(k)} & set(q_terms))
            if s > bs:
                best, bs = name, s
        links = (self.fallback["categories"][best]["links"][campus] if best else []) + self.fallback["general"][campus]
        core = self._core("degraded", "The AI assistant is temporarily unavailable, so I can't search documents right now. "
                          "These verified pages are the best place to look:", [], 0.0, "links")
        core["links"], core["contact"] = links, self.router.contact(campus, "helpdesk")
        return core

    # ---- routing -------------------------------------------------------
    def _route(self, campus, q, q_terms, student_ref, core, guard, today) -> dict:
        dept, confident, suggested = self.router.classify(q_terms, core.get("dept_hint"), guard)
        sensitive = self.router.depts[dept]["sensitive"] or guard is not None
        reason = guard or core["status"]
        ctx = {"assistant_status": core["status"], "guard": guard, "confidence": core["confidence"], "as_of": today.isoformat(),
               "documents": [{"doc_id": c["doc_id"], "version": c["version"], "title": c["title"]} for c in core["citations"]],
               "routing_confident": confident}
        return self.router.create(campus, student_hash(self.s.audit_salt, campus, student_ref), redact(q), reason, dept,
                                  suggested, "high" if sensitive else "normal", ctx)

    # ---- helpers -------------------------------------------------------
    @staticmethod
    def _core(status, answer, citations, confidence, mode, route=False, dept_hint=None, deps=None) -> dict:
        return {"status": status, "answer": answer, "citations": citations, "confidence": round(confidence, 2),
                "mode": mode, "route": route, "dept_hint": dept_hint, "_deps": deps or set()}

    @staticmethod
    def _cite(n, d, chunk) -> dict:
        return {"n": n, "doc_id": d.doc_id, "title": d.title, "version": d.version, "section": chunk.section,
                "effective_from": d.effective_from.isoformat(), "effective_to": d.effective_to.isoformat() if d.effective_to else None,
                "owner": d.owner, "source_url": d.source_url, "last_reviewed": d.last_reviewed.isoformat() if d.last_reviewed else None}

    def _extract(self, q_terms, chunk, n: int = 3, max_words: int = 70) -> str:
        sents = _sentences(chunk.text)
        qs = set(q_terms)
        scored = [(sum(self.index.idf(t) for t in qs if t in set(tokenize(s))), i, s) for i, s in enumerate(sents)]
        pick = sorted(sorted(scored, key=lambda x: -x[0])[:n], key=lambda x: x[1])
        if any(x[0] > 0 for x in pick):
            pick = [x for x in pick if x[0] > 0]
        out, words = [], 0
        for _, _, s in pick:
            w = len(s.split())
            if out and words + w > max_words:
                break
            out.append(s)
            words += w
        return " ".join(out)

    def status(self) -> dict:
        return {
            "as_of": self.today().isoformat(), "corpus_epoch": self.corpus.epoch, "documents": len(self.corpus.docs),
            "cache": self.cache.stats(), "llm": self.llm.status(), "chaos": self.chaos.as_dict(),
            "tickets": self.router.stats(), **self.metrics.snapshot(),
        }
