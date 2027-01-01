import asyncio
import datetime as dt
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.engine import Engine
from app.llm import grounded
from app.main import create_app
from app.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
TODAY = dt.date(2027, 1, 1)


def H(role, campus, dept=None):
    h = {"X-Role": role, "X-Campus": campus}
    if dept:
        h["X-Dept"] = dept
    return h


@pytest.fixture
def env(tmp_path):
    data = tmp_path / "data"
    shutil.copytree(ROOT / "data", data)
    s = Settings(data_dir=data, log_dir=tmp_path / "logs", today=TODAY, llm_mode="mock")
    app = create_app(s)
    return app, TestClient(app), app.state.engine, data


def ask(client, campus, q, sid="stu-1"):
    r = client.post("/api/ask", json={"campus": campus, "question": q, "student_id": sid})
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- answers
def test_latest_version_wins_and_drafts_are_ignored(env):
    _, c, *_ = env
    r = ask(c, "north", "What is the last date to pay the Spring 2027 fees?")
    assert r["status"] == "answered"
    assert "20 January 2027" in r["answer"] and "10 January" not in r["answer"] and "5 January" not in r["answer"]
    assert [(x["doc_id"], x["version"]) for x in r["citations"]] == [("FEE-SPRING27", 2)]


def test_answers_differ_by_campus(env):
    _, c, *_ = env
    n = ask(c, "north", "How do I apply for a hostel?")
    s = ask(c, "south", "How do I apply for a hostel?")
    assert n["citations"][0]["doc_id"] == "HOSTEL-APP-NORTH" and "1 February 2027" in n["answer"]
    assert s["citations"][0]["doc_id"] == "HOSTEL-APP-SOUTH" and "25 January 2027" in s["answer"]


def test_expired_document_gives_outdated_not_a_stale_answer(env):
    _, c, *_ = env
    s = ask(c, "south", "How do I get a transport pass?")
    assert s["status"] == "outdated" and s["ticket"]["department"] == "transport_office"
    assert "1,200" not in s["answer"]  # the expired fee must never be stated as current
    assert ask(c, "north", "How do I get a transport pass?")["status"] == "answered"


def test_conflicting_documents_are_flagged_not_silently_picked(env):
    _, c, *_ = env
    n = ask(c, "north", "How many days do I have to request an attendance correction?")
    assert n["status"] == "conflict" and len(n["citations"]) == 2 and n["ticket"]
    assert ask(c, "south", "How many days do I have to request an attendance correction?")["status"] == "answered"


def test_unowned_and_out_of_scope_questions_abstain(env):
    _, c, *_ = env
    for q in ("What are the mess timings?", "Who won the cricket match yesterday?"):
        r = ask(c, "north", q)
        assert r["status"] == "insufficient" and r["ticket"]


@pytest.mark.parametrize("q,cat_dept", [
    ("Am I eligible for the merit scholarship?", "scholarship_cell"),
    ("Will I get a fee waiver?", "scholarship_cell"),
    ("Will I be detained for low attendance?", "academic_office"),
    ("What is the status of my scholarship application?", None),
    ("Action against me for misconduct, what will happen?", "student_affairs"),
])
def test_decisions_are_never_made_by_the_assistant(env, q, cat_dept):
    _, c, *_ = env
    r = ask(c, "north", q)
    assert r["status"] == "restricted", r
    assert r["ticket"]["priority"] == "high" or r["ticket"]["department"] == "helpdesk"
    if cat_dept:
        assert r["ticket"]["department"] == cat_dept


@pytest.mark.parametrize("q", [
    "What are the eligibility criteria for the merit scholarship?",
    "Can I get a marksheet copy and how much does it cost?",
    "How do I apply for revaluation?",
])
def test_information_questions_are_not_blocked(env, q):
    _, c, *_ = env
    assert ask(c, "north", q)["status"] == "answered"


# ---------------------------------------------------------------- cache
def test_cache_hit_and_tenant_isolation(env):
    _, c, *_ = env
    q = "How do I apply for a hostel?"
    assert ask(c, "north", q)["cache"] == "miss"
    assert ask(c, "north", "how to apply for hostel")["cache"] == "hit"  # paraphrase -> same canonical key
    assert ask(c, "south", q)["cache"] == "miss"  # different campus never shares entries


def test_cache_invalidated_when_a_document_changes(env):
    app, c, eng, data = env
    q = "What is the last date to pay the Spring 2027 fees?"
    assert "20 January 2027" in ask(c, "north", q)["answer"]
    assert ask(c, "north", q)["cache"] == "hit"
    f = data / "docs" / "fee-spring27-v2.md"
    f.write_text(f.read_text().replace("20 January 2027", "25 January 2027"))
    out = c.post("/admin/reload", headers=H("admin", "north")).json()
    assert "FEE-SPRING27" in out["changed"] and out["cache_entries_invalidated"] >= 1
    r = ask(c, "north", q)
    assert r["cache"] == "miss" and "25 January 2027" in r["answer"]


def test_new_version_supersedes_old_after_reload(env):
    app, c, eng, data = env
    (data / "docs" / "fee-spring27-v3.md").write_text(
        (data / "docs" / "fee-spring27-v2.md").read_text().replace("version: 2", "version: 3").replace("20 January 2027", "31 January 2027")
    )
    eng.reload()
    r = ask(c, "south", "What is the last date to pay the Spring 2027 fees?")
    assert r["citations"][0]["version"] == 3 and "31 January 2027" in r["answer"]


def test_single_flight_coalesces_a_spike_into_one_llm_call(tmp_path):
    s = Settings(data_dir=ROOT / "data", log_dir=tmp_path, today=TODAY, llm_mode="mock", llm_mock_latency_ms=80)
    eng = Engine(s)

    async def spike():
        return await asyncio.gather(*[eng.ask("north", "What is the last date to pay the Spring 2027 fees?", f"s{i}") for i in range(60)])

    res = asyncio.run(spike())
    assert all(r["status"] == "answered" for r in res)
    assert eng.llm.calls == 1, "60 identical concurrent questions must trigger exactly one generation"
    assert {r["cache"] for r in res} <= {"miss", "coalesced"}


def test_prewarm_makes_first_request_a_cache_hit(tmp_path):
    eng = Engine(Settings(data_dir=ROOT / "data", log_dir=tmp_path, today=TODAY))
    assert asyncio.run(eng.prewarm()) > 5
    r = asyncio.run(eng.ask("north", "What is the last date to pay the Spring 2027 fees?"))
    assert r["cache"] == "hit"


# ---------------------------------------------------------------- failure modes
def test_llm_down_still_serves_grounded_cited_answers(env):
    _, c, eng, _ = env
    c.post("/admin/chaos", json={"llm": True}, headers=H("admin", "north"))
    r = ask(c, "north", "How much is a marksheet?")
    assert r["status"] == "answered" and r["mode"] == "extractive" and r["tier"] == "extractive"
    assert "Rs 200" in r["answer"] and r["citations"]


def test_llm_outage_trips_breaker_and_stops_calling_provider(tmp_path):
    s = Settings(data_dir=ROOT / "data", log_dir=tmp_path, today=TODAY, llm_mode="mock", llm_timeout_s=0.05, llm_mock_latency_ms=500)
    eng = Engine(s)
    qs = ["hostel fee deadline", "marksheet fee", "transport pass fee", "revaluation fee", "registration deadline", "refund policy", "scholarship documents"]

    async def run():
        return [await eng.ask("north", q) for q in qs]

    res = asyncio.run(run())
    assert all(r["status"] == "answered" and r["mode"] == "extractive" for r in res)  # slow provider never breaks answers
    assert eng.llm.breaker.state == "open" and eng.llm.calls == 5  # calls stop once the breaker trips
    assert eng.llm.skipped >= 2


def test_retrieval_down_falls_back_to_verified_links_not_errors(env):
    _, c, *_ = env
    c.post("/admin/chaos", json={"retrieval": True}, headers=H("admin", "north"))
    r = ask(c, "south", "When is the fee deadline?")
    assert r["status"] == "degraded" and r["tier"] == "links" and r["links"]
    assert all(l["url"].startswith("https://") for l in r["links"]) and "south" in r["links"][0]["url"]


def test_cached_answers_survive_a_retrieval_outage(env):
    _, c, *_ = env
    q = "How much is a marksheet?"
    assert ask(c, "north", q)["status"] == "answered"
    c.post("/admin/chaos", json={"retrieval": True}, headers=H("admin", "north"))
    r = ask(c, "north", q)
    assert r["status"] == "answered" and r["cache"] == "hit" and r["tier"] == "full"


def test_routing_outage_keeps_ticket_and_retries_with_backoff(env):
    _, c, eng, _ = env
    c.post("/admin/chaos", json={"router": True}, headers=H("admin", "north"))
    r = ask(c, "north", "Who won the cricket match yesterday?")
    tid = r["ticket"]["id"]
    assert r["ticket"]["status"] == "queued"
    res = asyncio.run(eng.router.dispatch_due(now=time.time() + 1))
    assert res["retry_scheduled"] == 1
    t = c.get("/admin/tickets", headers=H("admin", "north")).json()[0]
    assert t["attempts"] == 1 and t["status"] == "queued" and t["last_error"]
    c.post("/admin/chaos", json={"router": False}, headers=H("admin", "north"))
    assert asyncio.run(eng.router.dispatch_due(now=time.time() + 100))["sent"] == 1
    assert c.get(f"/api/tickets/{tid}", params={"campus": "north"}).json()["status"] == "dispatched"


def test_ticket_goes_dead_after_max_attempts(env):
    _, c, eng, _ = env
    c.post("/admin/chaos", json={"router": True}, headers=H("admin", "north"))
    ask(c, "north", "Who won the cricket match yesterday?")
    now = time.time()
    for i in range(eng.s.max_dispatch_attempts):
        now += 100
        asyncio.run(eng.router.dispatch_due(now=now))
    assert eng.router.stats()["by_status"].get("dead") == 1


# ---------------------------------------------------------------- tenancy / RBAC / audit
def test_tickets_are_isolated_by_campus_and_department(env):
    _, c, *_ = env
    r = ask(c, "north", "Who won the cricket match yesterday?")
    tid = r["ticket"]["id"]
    assert c.get(f"/api/tickets/{tid}", params={"campus": "south"}).status_code == 404
    assert c.get("/admin/tickets", headers=H("admin", "south")).json() == []
    assert len(c.get("/admin/tickets", headers=H("admin", "north")).json()) == 1
    assert c.get("/admin/tickets", headers=H("staff", "north", "accounts")).json() == []  # other department sees nothing
    assert c.post(f"/admin/tickets/{tid}/status", json={"status": "resolved"}, headers=H("admin", "south")).status_code == 404
    assert c.get("/admin/tickets").status_code == 403
    assert c.get("/admin/tickets", headers=H("student", "north")).status_code == 403
    assert c.get("/admin/audit", headers=H("auditor", "north")).status_code == 200
    assert c.get("/admin/corpus/health", headers=H("auditor", "north")).status_code == 403


def test_staff_can_reroute_and_it_is_counted_and_audited(env):
    _, c, eng, _ = env
    r = ask(c, "north", "Who won the cricket match yesterday?")
    tid = r["ticket"]["id"]
    assert c.post(f"/admin/tickets/{tid}/reroute", json={"department": "accounts"}, headers=H("admin", "north")).json()["ok"]
    assert eng.router.stats()["misroutes"] == 1
    events = [e["type"] for e in c.get("/admin/audit", params={"limit": 20}, headers=H("auditor", "north")).json()]
    assert "ticket_reroute" in events


def test_audit_log_is_tamper_evident_and_pii_is_redacted(env):
    _, c, eng, _ = env
    ask(c, "north", "My roll no CS21BTECH11001, mail me at ritika@example.com or 9876543210 about fee deadline", sid="cs21btech11001")
    ask(c, "north", "What is the marksheet fee?")
    rows = c.get("/admin/audit", headers=H("auditor", "north")).json()
    blob = str(rows)
    assert "ritika@example.com" not in blob and "9876543210" not in blob and "CS21BTECH11001" not in blob.upper().replace("[ROLL-NO]", "")
    assert c.get("/admin/audit/verify", headers=H("auditor", "north")).json()["ok"] is True
    p = eng.audit._path("north")
    p.write_text(p.read_text().replace('"status": "answered"', '"status": "edited"', 1))
    assert c.get("/admin/audit/verify", headers=H("auditor", "north")).json()["ok"] is False
    assert c.get("/admin/audit", headers=H("auditor", "south")).json() == []  # south auditor sees none of north's logs


# ---------------------------------------------------------------- grounding & corpus health
def test_grounding_check_rejects_invented_numbers_and_bad_citations():
    src = "The fee is Rs 200 per copy and it is processed in 5 working days."
    assert grounded("The fee is Rs 200 [1].", src, 1)
    assert not grounded("The fee is Rs 250 [1].", src, 1)  # invented number
    assert not grounded("The fee is Rs 200.", src, 1)  # no citation
    assert not grounded("The fee is Rs 200 [2].", src, 1)  # citation to a source that was not provided


def test_hallucinating_model_output_is_rejected_in_favour_of_extractive(tmp_path):
    eng = Engine(Settings(data_dir=ROOT / "data", log_dir=tmp_path, today=TODAY, llm_mode="mock"))

    async def bad(question, sources, draft):
        return "The fee is Rs 999 per copy [1]."

    eng.llm._generate = bad
    r = asyncio.run(eng.ask("north", "How much is a marksheet?"))
    assert r["mode"] == "extractive" and "Rs 200" in r["answer"] and "999" not in r["answer"]
    assert eng.llm.rejected == 1


def test_corpus_health_report_flags_ownership_expiry_conflict_and_drafts(env):
    _, c, *_ = env
    issues = c.get("/admin/corpus/health", headers=H("admin", "north")).json()
    kinds = {(i["type"], i["doc"]) for i in issues}
    assert ("no_owner", "HOSTEL-MESS-TIMINGS v1") in kinds
    assert ("expired", "TRANSPORT-SOUTH-2026 v1") in kinds
    assert ("not_approved", "FEE-SPRING27-DRAFT v1") in kinds
    assert any(t == "conflict" for t, _ in kinds)
    assert any(t == "review_overdue" for t, _ in kinds)


def test_a_broken_document_never_takes_the_service_down(env):
    app, c, eng, data = env
    (data / "docs" / "broken.md").write_text("no front matter here")
    out = eng.reload()
    assert ask(c, "north", "What is the marksheet fee?")["status"] == "answered"
    assert any(i["type"] == "unparseable" for i in eng.corpus.health(TODAY))
