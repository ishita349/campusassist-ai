# Architecture

## Components

```mermaid
flowchart LR
  subgraph Channels
    W[Web widget]:::c
    WA[WhatsApp / email adapters]:::c
    HD[In-person helpdesk tool]:::c
  end
  Channels --> GW[API gateway<br/>SSO: campus + role claims]
  GW --> ENG

  subgraph ENG[Answer service - stateless, horizontally scaled]
    G[1 Guardrail<br/>decisions never answered] --> C{2 Cache<br/>campus + date + canonical query<br/>single-flight}
    C -- miss --> R[3 Retrieve<br/>approved, in-date, latest version,<br/>campus-visible only]
    R --> F[4 Freshness / conflict /<br/>confidence checks]
    F -- answerable --> GEN[5 Generate<br/>LLM with breaker + grounding check<br/>else extractive]
    F -- not answerable --> RT
  end

  GEN --> OUT[Answer + citations<br/>title, version, dates, owner, link]
  R <--> KB[(Document registry + search index<br/>owner, version, effective dates, campus)]
  GEN <--> LLM[[LLM provider]]
  C <--> RD[(Redis cache)]
  ENG --> AUD[(Per-campus hash-chained audit log)]

  subgraph RT[Routing - Option B slice]
    CL[Classify dept + confidence] --> TK[(Ticket outbox<br/>SQLite/Postgres)]
    TK --> DSP[Dispatcher<br/>retry, back-off, dead-letter] --> Q[Department queues / email]
  end

  ADM[Admin console<br/>doc health, reroute, audit] --> KB
  ADM --> TK
  ADM --> AUD
  classDef c fill:#eef3ff,stroke:#1f5fbf;
```

## Request path and outcomes

1. **Guardrail** (regex, deterministic): eligibility / academic / financial-aid / disciplinary / personal-record questions never get an answer - outcome `restricted` with the published policy shown for reference and a high-priority ticket to the responsible office.
2. **Cache** key = `campus | today | sorted canonical query terms`. Synonyms and stop-words are folded, so "bus pass" and "how do I get a transport pass" share an entry. Entries depend on document ids, topics and categories; reloading a changed document invalidates exactly those entries. Concurrent identical misses are coalesced into one computation.
3. **Retrieve** only from documents that are `approved`, owned, in effect today, visible to the campus and not superseded (`app/corpus.py::states`).
4. **Decide**: `answered` (enough coverage of the question's terms) | `conflict` (two active documents on one topic) | `outdated` (only an expired / not-yet-effective document matches) | `insufficient`. Non-answers create a ticket.
5. **Generate**: the model may only rephrase retrieved text. Output is rejected if it lacks valid `[n]` citations or contains any number not present in the sources; then the extractive answer is used.
6. **Audit**: every request writes one record (redacted question, outcome, document versions used, cache/tier, ticket id) to the campus log; each record embeds the previous record's hash.

## Failure handling

| Failure | Detection | Behaviour | Recovery |
|---|---|---|---|
| AI provider slow / down | 2 s timeout, 5 consecutive failures | breaker opens, extractive cited answers | half-open probe after 10 s |
| Model invents a fact | grounding check (citations + numbers) | fall back to extractive | n/a |
| Retrieval / index down | exception | cache hits still served; misses get verified links + contact | automatic on next request |
| Routing queue down | dispatch exception | ticket already persisted; student has an id | retry 2,4,8,16,32 s, then `dead` + alert |
| Malformed document | parser error | that file skipped and reported; rest unaffected | fix file, `POST /admin/reload` |
| Document changes during a spike | corpus epoch + dependency sets | targeted invalidation; in-flight stale results are not cached | automatic |
| Cache flush / cold start | n/a | single-flight coalescing + pre-warm top FAQs | warm-up |

## Multi-campus and roles

- Campus is part of the cache key, document visibility filter, ticket row, audit file name and every admin query.
- Roles: `student` (ask, own ticket status), `staff` (campus + department queue), `admin` (campus-wide queue, corpus health, reload), `auditor` (read audit + verify chain). Prototype reads them from headers; production takes them from SSO.
- PII: emails, phone numbers and roll-number patterns are redacted from stored questions; student ids are salted hashes.

## Production mapping

| Prototype | Production |
|---|---|
| in-process dict cache | Redis with the same key / dependency scheme |
| BM25 in memory | OpenSearch / pgvector hybrid search (BM25 + embeddings) + reranker |
| markdown + front matter | ingestion from PDFs/web/email into a document registry with an owner workflow |
| SQLite + local outbox | Postgres + queue (SQS / RabbitMQ) + helpdesk-system API |
| header auth | SSO / OIDC with campus and role claims |
| JSONL audit | append-only store with retention policy |
| `/metrics` JSON | Prometheus + dashboards + alerts (breaker open, dead tickets, expiring docs) |
