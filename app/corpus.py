"""Approved-document corpus with ownership, versions and effective dates.

A document may be *served* to a student only if it is:
  approved, has an accountable owner, is in effect today, is visible to the
  student's campus, and is not superseded by a newer approved version.
Anything else is kept (for audit and "outdated" detection) but never quoted
as current guidance.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Doc:
    doc_id: str
    version: int
    title: str
    category: str
    topic: str
    owner: str
    owner_dept: str
    campuses: tuple
    effective_from: dt.date
    effective_to: dt.date | None
    status: str
    source_url: str
    last_reviewed: dt.date | None
    body: str
    path: str
    content_hash: str

    @property
    def key(self) -> tuple:
        return (self.doc_id, self.version)


def _date(v: str) -> dt.date | None:
    return dt.date.fromisoformat(v) if v else None


def _list(v: str) -> tuple:
    v = v.strip()
    if v.startswith("[") and v.endswith("]"):
        v = v[1:-1]
    return tuple(x.strip() for x in v.split(",") if x.strip())


def parse_doc(path: Path) -> Doc:
    raw = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
    if not m:
        raise ValueError("missing front matter")
    meta: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if line.strip() and not line.strip().startswith("#"):
            k, _, v = line.partition(":")
            meta[k.strip()] = v.strip()
    for req in ("doc_id", "version", "title", "effective_from", "status"):
        if not meta.get(req):
            raise ValueError(f"missing required field '{req}'")
    return Doc(
        doc_id=meta["doc_id"],
        version=int(meta["version"]),
        title=meta["title"],
        category=meta.get("category", "general"),
        topic=meta.get("topic", ""),
        owner=meta.get("owner", ""),
        owner_dept=meta.get("owner_dept", "helpdesk"),
        campuses=_list(meta.get("campuses", "[all]")),
        effective_from=_date(meta["effective_from"]),
        effective_to=_date(meta.get("effective_to", "")),
        status=meta["status"],
        source_url=meta.get("source_url", ""),
        last_reviewed=_date(meta.get("last_reviewed", "")),
        body=m.group(2).strip(),
        path=str(path),
        content_hash=hashlib.sha256(raw.encode()).hexdigest()[:16],
    )


class Corpus:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir) / "docs"
        self.docs: list[Doc] = []
        self.errors: list[dict] = []
        self.epoch = 0
        self._sig: dict[tuple, str] = {}
        self._state_cache: dict[tuple, dict] = {}

    # ---- loading -------------------------------------------------------
    def load(self) -> set[str]:
        """(Re)load all documents. Returns identifiers that changed:
        doc ids, topics and 'cat:<category>' tags, used for cache invalidation."""
        docs, errors = [], []
        for p in sorted(self.dir.glob("*.md")):
            try:
                docs.append(parse_doc(p))
            except Exception as e:  # a bad file must never take the service down
                errors.append({"path": p.name, "error": str(e)})
        new_sig = {d.key: d.content_hash for d in docs}
        changed_keys = {k for k in set(new_sig) | set(self._sig) if new_sig.get(k) != self._sig.get(k)}
        by_key = {d.key: d for d in docs}
        old_by_key = {d.key: d for d in self.docs}
        changed: set[str] = set()
        for k in changed_keys:
            d = by_key.get(k) or old_by_key.get(k)
            changed |= {d.doc_id, d.topic, f"cat:{d.category}"}
        self.docs, self.errors, self._sig = docs, errors, new_sig
        if changed_keys:
            self.epoch += 1
            self._state_cache.clear()
        changed.discard("")
        return changed

    # ---- visibility / freshness ---------------------------------------
    @staticmethod
    def visible(d: Doc, campus: str) -> bool:
        return "all" in d.campuses or campus in d.campuses

    def states(self, campus: str, today: dt.date) -> dict[tuple, str]:
        """doc key -> state, for documents visible to this campus."""
        ck = (campus, today, self.epoch)
        if ck in self._state_cache:
            return self._state_cache[ck]
        vis = [d for d in self.docs if self.visible(d, campus)]

        def servable_now(d: Doc) -> bool:
            return d.status == "approved" and bool(d.owner) and d.effective_from <= today

        st: dict[tuple, str] = {}
        for d in vis:
            if d.status != "approved":
                s = "not_approved"
            elif not d.owner:
                s = "no_owner"
            elif d.effective_from > today:
                s = "not_yet_effective"
            elif d.effective_to and d.effective_to < today:
                s = "expired"
            elif any(o.doc_id == d.doc_id and o.version > d.version and servable_now(o) for o in vis):
                s = "superseded"
            else:
                s = "active"
            st[d.key] = s
        self._state_cache[ck] = st
        return st

    def conflicts(self, campus: str, today: dt.date) -> dict[str, list[str]]:
        """topic -> doc_ids, when >1 different documents are simultaneously active."""
        st = self.states(campus, today)
        groups: dict[str, set[str]] = {}
        for d in self.docs:
            if st.get(d.key) == "active" and d.topic:
                groups.setdefault(d.topic, set()).add(d.doc_id)
        return {t: sorted(ids) for t, ids in groups.items() if len(ids) > 1}

    def get(self, key: tuple) -> Doc:
        return next(d for d in self.docs if d.key == key)

    # ---- admin: corpus health -----------------------------------------
    def health(self, today: dt.date) -> list[dict]:
        issues: list[dict] = []
        for e in self.errors:
            issues.append({"severity": "high", "type": "unparseable", "doc": e["path"], "detail": e["error"]})
        for d in self.docs:
            ref = f"{d.doc_id} v{d.version}"
            if d.status != "approved":
                issues.append({"severity": "info", "type": "not_approved", "doc": ref, "detail": f"status={d.status}; never served"})
            if not d.owner:
                issues.append({"severity": "high", "type": "no_owner", "doc": ref, "detail": "no accountable owner; never served"})
            if d.effective_to:
                left = (d.effective_to - today).days
                if left < 0:
                    issues.append({"severity": "medium", "type": "expired", "doc": ref, "detail": f"expired {-left} day(s) ago; students get an 'outdated' answer"})
                elif left <= 14:
                    issues.append({"severity": "medium", "type": "expiring_soon", "doc": ref, "detail": f"expires in {left} day(s); owner must renew or replace"})
            if not d.last_reviewed or (today - d.last_reviewed).days > 180:
                issues.append({"severity": "medium", "type": "review_overdue", "doc": ref, "detail": f"last reviewed {d.last_reviewed}"})
        for campus in ("north", "south"):
            for topic, ids in self.conflicts(campus, today).items():
                issues.append({"severity": "high", "type": "conflict", "doc": ", ".join(ids), "detail": f"{len(ids)} active documents on topic '{topic}' at {campus} campus"})
        return issues
