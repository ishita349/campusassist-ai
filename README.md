# CampusAssist AI - Smart Campus Helpdesk prototype

Prototype for **The Unforeseen - AI Case Competition** (CampusAssist AI case).

**Decision:** build **Option A (retrieval-grounded, cited answers)** first, with a thin slice of **Option B (smart routing)** for everything the assistant must not or cannot answer. **Option C (proactive recommender)** is deferred until consent and privacy controls exist.

> All documents, dates, fees and contacts in `data/` are **synthetic demo data** for two made-up campuses (`north`, `south`). Nothing here is real university policy.

## Screenshots (real output of this prototype)

The app has three views: **Student** (chat with cited answers, a live "how this answer was produced" trace and a ticket tracker), **Staff console** (ticket queue with re-routing, document health, hash-chained audit trail) and **Resilience lab** (switch off the AI, search or routing; fire a traffic spike).

| Cited answer (latest version wins) | Outdated: expired circular is not quoted as current |
|---|---|
| ![answer](docs/screenshots/1_answer.png) | ![outdated](docs/screenshots/2_outdated.png) |
| **Conflict: two approved notices disagree** | **Restricted: it will not decide eligibility** |
| ![conflict](docs/screenshots/3_conflict.png) | ![restricted](docs/screenshots/4_restricted.png) |
| **Degraded: retrieval down, verified links instead of an error** | **Staff console** |
| ![degraded](docs/screenshots/6_degraded.png) | ![staff](docs/screenshots/7_staff.png) |

![lab](docs/screenshots/8_lab.png)

*Resilience lab: AI provider switched off, then a 300-request spike. Zero failures, answers still cited.*

## What it does

| Case requirement | How the prototype handles it |
|---|---|
| Retrieve supporting approved documents | BM25 index over sections of approved documents only (`app/index.py`) |
| Concise, source-linked answer | Every answer cites title, **version**, effective dates, owner, last review and a link |
| Say when information is insufficient or outdated | Explicit outcomes: `insufficient`, `outdated` (expired doc), `conflict` (two active docs disagree) |
| Route unresolved cases to the right office | Classifier + durable ticket outbox + retries + status tracking (`app/router.py`) |
| Must not decide eligibility / academic / financial-aid / disciplinary matters | Deterministic guardrail (`app/guard.py`) -> `restricted`: shows published policy for reference, routes to the human office, high priority |
| Spikes at registration / fee / result windows | Version-aware cache, single-flight coalescing, pre-warming of top FAQs |
| Slow or unavailable document source, AI provider or routing service | 4-tier degradation ladder (below); failure injection built in |
| Multiple campuses, isolated documents, admins, audit logs | Campus in every cache key / doc filter / ticket / audit file; role + campus + department scoping; hash-chained audit log |

### Degradation ladder (each tier still serves the student)

| Tier | Trigger | Student sees |
|---|---|---|
| 0 full | all healthy | generated, cited answer |
| 1 extractive | AI provider down / slow / circuit breaker open / output failed grounding check | the approved text quoted directly, still cited |
| 2 links | retrieval or index down (cache hits are still served) | verified static links + office contact |
| 3 ticket | routing queue down | ticket is stored first, student gets an id, dispatch retries with back-off (2-32 s), then dead-letter |

## Live demo (no install)

Deployed from this repo with the included `render.yaml` (Render, free tier): **https://campusassist-ai-mze3.onrender.com**. The free tier sleeps when idle, so the first load can take about a minute. To deploy your own copy: Render > New > Blueprint > pick this repo.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -r requirements.txt
CA_NOW=2027-01-01 uvicorn app.main:app --port 8000     # Windows PowerShell: $env:CA_NOW="2027-01-01"; uvicorn app.main:app --port 8000
# open http://localhost:8000
```

**Windows (PowerShell):**

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
$env:CA_NOW="2027-01-01"
python -m uvicorn app.main:app --port 8000
```

**No install (GitHub Codespaces):** on the repo page click **Code > Codespaces > Create codespace**, then in its terminal run `pip install -r requirements.txt` and `CA_NOW=2027-01-01 python -m uvicorn app.main:app --port 8000`, and click **Open in Browser** on the popup.

`CA_NOW` pins "today" so the demo documents line up with their effective dates (the sample corpus is written for 1 Jan 2027). Leave it unset to use the real date (then most sample documents will be expired, which is itself a demo of the `outdated` path).

No API key is needed. By default the answer generator is a **simulator** (`CA_LLM=mock`) so the demo works offline. To use a real model: `export ANTHROPIC_API_KEY=...; export CA_LLM=anthropic` (optional `CA_LLM_MODEL`). *The live-API path is written but was not exercised against the real API in our testing.* `CA_LLM=off` forces extractive answers only.

## Tests, evaluation, load test

```bash
pytest -q                                   # 31 tests: versions, campuses, cache, failures, RBAC, audit, PII
python scripts/eval.py questions.jsonl      # 44-question dev set  (also: heldout.jsonl, heldout2.jsonl)
python scripts/loadtest.py all              # ~2.5 min; spawns a server per scenario, 150 rps x 20 s
```

### Results we measured (single uvicorn worker, client on the same machine)

**Load test: 3,000 requests at 150 rps** (80% head FAQs, 15% long tail, 5% unresolvable). The LLM is *simulated*: 400 ms per call, 8 concurrent calls, 2 s timeout.

| Scenario | p50 | p95 | p99 | 5xx / failed | Notes |
|---|---|---|---|---|---|
| no cache (baseline) | 106 ms | 2,138 ms | 2,222 ms | 0 | provider saturates; 97% of answers fall back to extractive |
| cache, cold start | 2 ms | 291 ms | 404 ms | 0 | 80% served by cache / coalescing, 134 LLM calls (vs 615) |
| cache, pre-warmed | 1.8 ms | 9.6 ms | 403 ms | 0 | 134 LLM calls |
| AI provider down | 1.8 ms | 3.4 ms | 14 ms | 0 | cached answers served; misses answered extractively |
| retrieval down | 1.7 ms | 2.0 ms | 2.7 ms | 0 | cached answers served; misses get verified links |

Headroom probe: offered 500 rps -> one worker saturated at about 238 rps (p95 630 ms). Scale out statelessly behind a shared cache.

**Answer quality** (`scripts/eval.py`): dev set 44/44 correct behaviour, but we tuned on it, so treat it as a regression suite. On a second held-out set of 16 questions (`heldout2.jsonl`, written before the last round of fixes; we used it afterwards to pick one parameter and fix one regex bug, so treat it as indicative, not blind): **81% correct behaviour, 0 unsafe answers, 3 of 11 answerable questions wrongly abstained** (all safely routed to a human). The first held-out run (12 questions, before any paraphrase fixes) scored 42% - lexical retrieval is brittle on phrasing. Production fix: hybrid BM25 + embeddings + reranker. The safety property (never answer when unsure) held in every run. Question sets are small and written by us.

## Repo map

```
app/            engine.py (pipeline) | corpus.py (versions, owners, effective dates) | index.py (BM25)
                guard.py | cache.py | llm.py (breaker + grounding check) | router.py | audit.py | main.py (API) | static/index.html
data/           docs/*.md (19 synthetic documents with front matter) | departments.json | fallback_links.json | faq_seed.json
tests/  eval/  scripts/  docs/ (ARCHITECTURE.md, DEMO_SCRIPT.md, screenshots/)
```

Document front matter (the "ownership, effective dates and invalidation" rules): `doc_id, version, title, category, topic, owner, owner_dept, campuses, effective_from, effective_to, status, source_url, last_reviewed`. A document is served only if it is `approved`, has an **owner**, is in effect today, is visible to the campus, and is not superseded. Two active documents on the same `topic` = `conflict`. `GET /admin/corpus/health` lists expired, expiring, ownerless, overdue-review and conflicting documents.

## API (selected)

| Endpoint | Purpose |
|---|---|
| `POST /api/ask` `{campus, question, student_id}` | answer / outcome + citations + ticket |
| `GET /api/tickets/{id}?campus=` | student ticket status |
| `GET /admin/tickets`, `POST /admin/tickets/{id}/status\|reroute` | staff queue (scoped to campus + department) |
| `GET /admin/corpus/health`, `POST /admin/reload` | document health; hot reload with targeted cache invalidation |
| `GET /admin/audit`, `GET /admin/audit/verify` | per-campus audit log and tamper check |
| `POST /admin/chaos` | demo-only failure injection (`llm`, `retrieval`, `router`) |
| `GET /metrics`, `GET /health` | counters, latency percentiles, cache and breaker state |

Auth is **simulated** with `X-Role` / `X-Campus` / `X-Dept` headers. In production these come from verified SSO claims, never from the client.

## What is simulated / not built (be honest about it)

- Generator is a simulator by default; live Anthropic path untested. Latency and concurrency of the provider are assumptions.
- Retrieval is lexical (BM25 + synonyms). No embeddings, no reranker.
- In-process cache and SQLite stand in for Redis and a managed queue/DB; dispatch writes to a local outbox instead of email / helpdesk software.
- No SSO, no WhatsApp / email channel adapters, no document ingestion from PDFs (documents are markdown with front matter).
- Option C (proactive recommender) is intentionally not built.
