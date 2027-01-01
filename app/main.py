"""HTTP API. Run:  uvicorn app.main:app --reload

Auth note: this prototype reads the caller's role/campus from headers
(X-Role, X-Campus, X-Dept) as a stand-in for SSO/OIDC claims. In production the
campus and role come from the verified token, never from the client.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .engine import Engine
from .settings import Settings

STATIC = Path(__file__).parent / "static"


class AskIn(BaseModel):
    campus: str
    question: str = Field(min_length=1, max_length=1000)
    student_id: str = "anonymous"


class StatusIn(BaseModel):
    status: str


class RerouteIn(BaseModel):
    department: str


class ChaosIn(BaseModel):
    llm: bool | None = None
    retrieval: bool | None = None
    router: bool | None = None


def create_app(settings: Settings | None = None) -> FastAPI:
    engine = Engine(settings)
    s = engine.s

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if s.prewarm:
            await engine.prewarm()

        async def dispatcher():
            while True:
                try:
                    await engine.router.dispatch_due()
                except Exception:
                    engine.metrics.c["dispatcher_errors"] += 1
                await asyncio.sleep(s.dispatch_interval_s)

        task = asyncio.create_task(dispatcher())
        yield
        task.cancel()

    app = FastAPI(title="CampusAssist AI (prototype)", version="0.1", lifespan=lifespan)
    app.state.engine = engine
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def campus_ok(campus: str) -> str:
        if campus not in s.campuses:
            raise HTTPException(400, f"unknown campus '{campus}'")
        return campus

    def principal(x_role: str | None = Header(None), x_campus: str | None = Header(None), x_dept: str | None = Header(None)):
        return {"role": x_role, "campus": x_campus, "dept": x_dept}

    def need(*roles: str):
        def dep(p=Depends(principal)):
            if p["role"] not in roles or p["campus"] not in s.campuses:
                raise HTTPException(403, f"requires role {roles} scoped to a campus")
            if p["role"] == "staff" and not p["dept"]:
                raise HTTPException(403, "staff must be scoped to a department")
            return p
        return dep

    # ---- public --------------------------------------------------------
    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/health")
    def health():
        return {"ok": True, "documents": len(engine.corpus.docs), "as_of": engine.today().isoformat()}

    @app.get("/metrics")
    def metrics():
        return engine.status()

    @app.post("/api/ask")
    async def ask(body: AskIn):
        return await engine.ask(campus_ok(body.campus), body.question, body.student_id)

    @app.get("/api/tickets/{tid}")
    def ticket(tid: str, campus: str = Query(...)):
        v = engine.router.view(engine.router.get(campus_ok(campus), tid))
        if not v:
            raise HTTPException(404, "ticket not found")
        return {k: v[k] for k in ("id", "department_name", "status", "priority", "contact", "sla_hours")}

    @app.get("/api/examples")
    def examples():
        return [x for x in engine.seed][:8]

    # ---- staff / admin (campus-scoped) --------------------------------
    @app.get("/admin/tickets")
    def tickets(status: str | None = None, p=Depends(need("staff", "admin"))):
        dept = p["dept"] if p["role"] == "staff" else None
        return engine.router.list(p["campus"], dept, status)

    @app.post("/admin/tickets/{tid}/status")
    def set_status(tid: str, body: StatusIn, p=Depends(need("staff", "admin"))):
        row = engine.router.get(p["campus"], tid)
        if not row or (p["role"] == "staff" and row["department"] != p["dept"]):
            raise HTTPException(404, "ticket not found")
        try:
            engine.router.set_status(p["campus"], tid, body.status)
        except ValueError as e:
            raise HTTPException(400, str(e))
        engine.audit.write(p["campus"], {"type": "ticket_status", "ticket": tid, "status": body.status, "by": p["role"]})
        return {"ok": True}

    @app.post("/admin/tickets/{tid}/reroute")
    def reroute(tid: str, body: RerouteIn, p=Depends(need("staff", "admin"))):
        row = engine.router.get(p["campus"], tid)
        if not row or (p["role"] == "staff" and row["department"] != p["dept"]):
            raise HTTPException(404, "ticket not found")
        try:
            engine.router.reroute(p["campus"], tid, body.department)
        except ValueError as e:
            raise HTTPException(400, str(e))
        engine.audit.write(p["campus"], {"type": "ticket_reroute", "ticket": tid, "to": body.department, "by": p["role"]})
        return {"ok": True}

    @app.get("/admin/corpus/health")
    def corpus_health(p=Depends(need("admin"))):
        return engine.corpus.health(engine.today())

    @app.post("/admin/reload")
    def reload(p=Depends(need("admin"))):
        out = engine.reload()
        engine.audit.write(p["campus"], {"type": "corpus_reload", **out})
        return out

    @app.get("/admin/audit")
    def audit(limit: int = 50, p=Depends(need("auditor", "admin"))):
        return engine.audit.read(p["campus"], min(limit, 500))

    @app.get("/admin/audit/verify")
    def audit_verify(p=Depends(need("auditor", "admin"))):
        return engine.audit.verify(p["campus"])

    # ---- demo-only failure injection ----------------------------------
    @app.post("/admin/chaos")
    def chaos(body: ChaosIn, p=Depends(need("admin"))):
        if not s.demo_mode:
            raise HTTPException(404)
        for k, v in body.model_dump().items():
            if v is not None:
                setattr(engine.chaos, k, v)
        return engine.chaos.as_dict()

    @app.post("/admin/dispatch")
    async def dispatch(p=Depends(need("admin"))):
        return await engine.router.dispatch_due()

    return app


app = create_app()
