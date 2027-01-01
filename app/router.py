"""Option B (thin slice): classify unresolved questions and route them to the
right office with context, retries and status tracking.

* Durable outbox pattern: the ticket is written to SQLite FIRST, then
  dispatched asynchronously. If dispatch fails the student still has a ticket
  id, and retries use exponential back-off (2,4,8,16,32 s) before 'dead'.
* Safeguards against incorrect routing: low-confidence cases go to the
  campus triage desk (human), sensitive categories always land with a human
  owner at high priority, and staff can re-route (misroutes are counted).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path

from .textproc import tokenize

GUARD_DEPT = {"disciplinary": "student_affairs", "financial_aid_decision": "scholarship_cell", "academic_decision": "academic_office"}


class Router:
    def __init__(self, settings, chaos, db_path: Path | None = None):
        self.s, self.chaos = settings, chaos
        cfg = json.loads((Path(settings.data_dir) / "departments.json").read_text())
        self.depts, self.contacts = cfg["departments"], cfg["contacts"]
        self.kw = {k: {t for kw in v["keywords"] for t in tokenize(kw)} for k, v in self.depts.items()}
        Path(settings.log_dir).mkdir(parents=True, exist_ok=True)
        self.outbox_dir = Path(settings.log_dir) / "outbox"
        self.outbox_dir.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(db_path or Path(settings.log_dir) / "tickets.db"), check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS tickets(
                id TEXT PRIMARY KEY, campus TEXT NOT NULL, department TEXT NOT NULL, suggested TEXT,
                status TEXT NOT NULL, priority TEXT NOT NULL, attempts INTEGER DEFAULT 0,
                next_attempt REAL DEFAULT 0, question TEXT, reason TEXT, context TEXT,
                student TEXT, rerouted_from TEXT, last_error TEXT, created REAL, updated REAL)"""
        )
        self.db.commit()
        self.misroutes = 0

    # ---- classification ------------------------------------------------
    def classify(self, q_terms, hint_dept: str | None = None, guard: str | None = None):
        """Returns (department, confident, suggested_department)."""
        if guard in GUARD_DEPT:
            if guard == "financial_aid_decision" and hint_dept in {"accounts", "scholarship_cell"}:
                return hint_dept, True, None  # refunds go to Accounts, scholarships to the Scholarship Cell
            return GUARD_DEPT[guard], True, None
        terms = set(q_terms)
        scores = {k: len(terms & kws) for k, kws in self.kw.items() if k != "helpdesk"}
        if hint_dept in scores:
            scores[hint_dept] += 3
        ranked = sorted(scores.items(), key=lambda x: -x[1])
        (d1, s1), (_, s2) = ranked[0], ranked[1]
        if s1 >= 2 and s1 >= 1.5 * s2:
            return d1, True, None
        return "helpdesk", False, (d1 if s1 > 0 else None)  # human triage decides

    def contact(self, campus: str, dept: str) -> dict:
        return self.contacts.get(campus, {}).get(dept, self.contacts[campus]["helpdesk"])

    # ---- tickets -------------------------------------------------------
    def create(self, campus, student, question, reason, dept, suggested, priority, context) -> dict:
        tid = "T-" + uuid.uuid4().hex[:8].upper()
        now = time.time()
        with self.lock:
            self.db.execute(
                "INSERT INTO tickets(id,campus,department,suggested,status,priority,attempts,next_attempt,question,reason,context,student,created,updated)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (tid, campus, dept, suggested, "queued", priority, 0, 0, question, reason, json.dumps(context), student, now, now),
            )
            self.db.commit()
        return self.view(self.get(campus, tid))

    def get(self, campus: str, tid: str):
        with self.lock:
            return self.db.execute("SELECT * FROM tickets WHERE id=? AND campus=?", (tid, campus)).fetchone()

    def view(self, row) -> dict | None:
        if row is None:
            return None
        return {
            "id": row["id"], "campus": row["campus"], "department": row["department"],
            "department_name": self.depts[row["department"]]["name"], "status": row["status"],
            "priority": row["priority"], "attempts": row["attempts"], "reason": row["reason"],
            "suggested_department": row["suggested"], "rerouted_from": row["rerouted_from"],
            "contact": self.contact(row["campus"], row["department"]),
            "sla_hours": self.depts[row["department"]]["sla_hours"],
        }

    def list(self, campus: str, dept: str | None = None, status: str | None = None) -> list[dict]:
        q, args = "SELECT * FROM tickets WHERE campus=?", [campus]
        if dept:
            q += " AND department=?"; args.append(dept)
        if status:
            q += " AND status=?"; args.append(status)
        with self.lock:
            rows = self.db.execute(q + " ORDER BY created DESC LIMIT 200", args).fetchall()
        out = []
        for r in rows:
            v = self.view(r)
            v.update(question=r["question"], context=json.loads(r["context"] or "{}"), last_error=r["last_error"])
            out.append(v)
        return out

    def set_status(self, campus: str, tid: str, status: str) -> bool:
        if status not in {"acknowledged", "resolved"}:
            raise ValueError("staff can set: acknowledged, resolved")
        with self.lock:
            cur = self.db.execute("UPDATE tickets SET status=?, updated=? WHERE id=? AND campus=?", (status, time.time(), tid, campus))
            self.db.commit()
        return cur.rowcount > 0

    def reroute(self, campus: str, tid: str, dept: str) -> bool:
        if dept not in self.depts:
            raise ValueError("unknown department")
        with self.lock:
            row = self.db.execute("SELECT department FROM tickets WHERE id=? AND campus=?", (tid, campus)).fetchone()
            if not row:
                return False
            self.db.execute(
                "UPDATE tickets SET department=?, rerouted_from=?, status='queued', attempts=0, next_attempt=0, updated=? WHERE id=? AND campus=?",
                (dept, row["department"], time.time(), tid, campus),
            )
            self.db.commit()
        self.misroutes += 1
        return True

    # ---- dispatch with retries ----------------------------------------
    async def dispatch_due(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        with self.lock:
            rows = self.db.execute("SELECT * FROM tickets WHERE status='queued' AND next_attempt<=?", (now,)).fetchall()
        sent = failed = dead = 0
        for r in rows:
            try:
                if self.chaos.router:
                    raise ConnectionError("department queue unreachable (simulated)")
                path = self.outbox_dir / f"{r['campus']}-{r['department']}.jsonl"
                with path.open("a", encoding="utf-8") as f:  # stand-in for email / helpdesk-system API
                    f.write(json.dumps({"ticket": r["id"], "priority": r["priority"], "question": r["question"], "reason": r["reason"], "context": json.loads(r["context"] or "{}")}) + "\n")
                self._update(r["id"], status="dispatched", attempts=r["attempts"] + 1, last_error=None)
                sent += 1
            except Exception as e:
                attempts = r["attempts"] + 1
                if attempts >= self.s.max_dispatch_attempts:
                    self._update(r["id"], status="dead", attempts=attempts, last_error=str(e))
                    dead += 1
                else:
                    self._update(r["id"], attempts=attempts, next_attempt=now + 2 ** attempts, last_error=str(e))
                    failed += 1
        return {"sent": sent, "retry_scheduled": failed, "dead": dead}

    def _update(self, tid: str, **fields):
        fields["updated"] = time.time()
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.lock:
            self.db.execute(f"UPDATE tickets SET {cols} WHERE id=?", [*fields.values(), tid])
            self.db.commit()

    def stats(self) -> dict:
        with self.lock:
            rows = self.db.execute("SELECT status, COUNT(*) n FROM tickets GROUP BY status").fetchall()
        return {"by_status": {r["status"]: r["n"] for r in rows}, "misroutes": self.misroutes}
