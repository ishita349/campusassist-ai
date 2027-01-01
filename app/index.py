"""Small in-memory BM25 index over document sections (pure Python, no deps).

In production this is replaced by a managed search service (OpenSearch /
pgvector) behind the same `search` / `coverage` interface.
"""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass

from .textproc import tokenize


@dataclass
class Chunk:
    cid: int
    doc_key: tuple
    doc_id: str
    version: int
    section: str
    text: str
    tf: Counter
    length: int


def split_sections(body: str) -> list[tuple[str, str]]:
    parts = re.split(r"(?m)^##\s+", body)
    out = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        head, _, rest = p.partition("\n")
        if not rest:  # body without headings
            out.append(("", head.strip()))
        else:
            out.append((head.strip(), rest.strip()))
    return out


import os
OOV_W = float(os.getenv('CA_OOV_W', '1.0'))


class Index:
    K1, B = 1.4, 0.75

    def __init__(self, docs):
        self.chunks: list[Chunk] = []
        self.post: dict[str, list] = defaultdict(list)
        df: Counter = Counter()
        for d in docs:
            for section, text in split_sections(d.body):
                terms = tokenize(text) + tokenize(section) * 2 + tokenize(d.title) * 2 + tokenize(d.category)
                tf = Counter(terms)
                c = Chunk(len(self.chunks), d.key, d.doc_id, d.version, section, text, tf, len(terms))
                self.chunks.append(c)
                for t, n in tf.items():
                    self.post[t].append((c.cid, n))
                    df[t] += 1
        self.df = df
        self.N = max(len(self.chunks), 1)
        self.avgdl = sum(c.length for c in self.chunks) / self.N if self.chunks else 1.0

    def idf(self, t: str) -> float:
        n = self.df.get(t, 0)
        return math.log(1 + (self.N - n + 0.5) / (n + 0.5))

    def search(self, q_terms, pred, k: int = 4):
        scores: dict[int, float] = defaultdict(float)
        for t in set(q_terms):
            idf = self.idf(t)
            for cid, tf in self.post.get(t, ()):
                c = self.chunks[cid]
                if not pred(c):
                    continue
                denom = tf + self.K1 * (1 - self.B + self.B * c.length / self.avgdl)
                scores[cid] += idf * tf * (self.K1 + 1) / denom
        # Hybrid rank: BM25 x (0.5 + 0.5 * coverage) -> prefers chunks that contain ALL the asked-about terms
        adj = {cid: s * (0.5 + 0.5 * self.coverage(q_terms, self.chunks[cid])) for cid, s in scores.items()}
        ranked = sorted(adj.items(), key=lambda x: -x[1])[:k]
        return [(s, self.chunks[cid]) for cid, s in ranked]

    def coverage(self, q_terms, chunk: Chunk) -> float:
        """IDF-weighted share of query terms found in the chunk (0..1).
        Unknown words carry the highest IDF, so off-topic questions score low."""
        qs = set(q_terms)
        if not qs:
            return 0.0
        w = lambda t: self.idf(t) * (OOV_W if t not in self.df else 1.0)  # unseen words count less
        total = sum(w(t) for t in qs)
        got = sum(w(t) for t in qs if t in chunk.tf)
        return got / total if total else 0.0
