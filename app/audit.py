"""Per-campus, append-only, hash-chained audit log + PII redaction.

Each record stores the SHA-256 of the previous record, so any edit or deletion
breaks the chain and is caught by `verify()`.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from pathlib import Path

PII = [
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[email]"),
    (re.compile(r"(?<!\d)(?:\+?91[- ]?)?[6-9]\d{9}(?!\d)"), "[phone]"),
    (re.compile(r"\b[A-Za-z]{2}\d{2}[A-Za-z]{3,6}\d{4,6}\b"), "[roll-no]"),
]


def redact(text: str) -> str:
    for rx, rep in PII:
        text = rx.sub(rep, text)
    return text


def student_hash(salt: str, campus: str, ref: str) -> str:
    return hashlib.sha256(f"{salt}|{campus}|{ref}".encode()).hexdigest()[:12]


class AuditLog:
    def __init__(self, log_dir: Path):
        self.dir = Path(log_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._last: dict[str, str] = {}

    def _path(self, campus: str) -> Path:
        return self.dir / f"audit-{campus}.jsonl"

    def _tail_hash(self, campus: str) -> str:
        if campus in self._last:
            return self._last[campus]
        p = self._path(campus)
        h = "GENESIS"
        if p.exists():
            with p.open("rb") as f:
                last = None
                for last in f:
                    pass
            if last:
                h = json.loads(last)["hash"]
        self._last[campus] = h
        return h

    def write(self, campus: str, event: dict) -> None:
        with self._lock:
            prev = self._tail_hash(campus)
            rec = {"ts": round(time.time(), 3), **event, "prev": prev}
            rec["hash"] = hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest()
            with self._path(campus).open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec) + "\n")
            self._last[campus] = rec["hash"]

    def read(self, campus: str, limit: int = 50) -> list[dict]:
        p = self._path(campus)
        if not p.exists():
            return []
        lines = p.read_text(encoding="utf-8").splitlines()[-limit:]
        return [json.loads(x) for x in lines]

    def verify(self, campus: str) -> dict:
        p = self._path(campus)
        if not p.exists():
            return {"ok": True, "records": 0}
        prev, n = "GENESIS", 0
        for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            rec = json.loads(line)
            claimed = rec.pop("hash")
            if rec["prev"] != prev or hashlib.sha256(json.dumps(rec, sort_keys=True).encode()).hexdigest() != claimed:
                return {"ok": False, "records": n, "broken_at_line": i}
            prev, n = claimed, n + 1
        return {"ok": True, "records": n}
