# 3-minute product walkthrough (script)

Start the app with `CA_NOW=2027-01-01 uvicorn app.main:app --port 8000` and open http://localhost:8000.

| Time | Do | Say |
|---|---|---|
| 0:00 | Campus = North, click the **Latest version wins** card | "Students ask the same fee question thousands of times. The answer says 20 January, cites the **v2** notice, its dates and owner. The v1 notice (10 January) and an unapproved draft (5 January) are ignored." |
| 0:30 | Click **Hostel: differs per campus**, then switch to South and click again | "Same question, different campus, different process and dates. Documents and cache entries never cross campuses." |
| 1:00 | Click **Expired circular** (it switches to South itself) | "The only South transport circular expired on 31 December. We do not quote it as current. The assistant says it is outdated and opens a ticket with the Transport Office." Point at **Your request** on the right: the ticket tracker updates live. In another tab open **Staff console** and click **Acknowledge**; the student view moves on by itself. |
| 1:30 | Click **Two notices disagree** | "Two approved documents disagree (5 working days vs 7 calendar days). We show both, flag it to the owners and route the student. Open **Staff console**: Document health lists this conflict." |
| 2:00 | Click **Decision request** (Student tab) | "The assistant never decides eligibility. It shows the published criteria for reference and sends the question to the Scholarship Cell, high priority." |
| 2:20 | Open **Resilience lab**, switch on **Search / retrieval down**, go back to Student and ask a new question; then switch on **AI provider down** and ask a question that was answered before | "If search is down, students get verified links and a contact, not an error. Cached answers are still served. If the AI provider is down, we quote the approved text directly - still cited." |
| 2:45 | In **Resilience lab** click **Start spike** (300 requests); then in **Staff console** show the tiles and **Verify chain** | "Cache hit ratio, breaker state, tickets by status. Under a 150 rps spike the pre-warmed cache kept p95 at about 10 ms with zero failed requests." |

After each scenario, the panel on the right explains how the answer was produced (guardrail, cache, documents, answer, routing, audit). Reset failure toggles before the next run. Tickets and audit logs land in `logs/` (git-ignored).
