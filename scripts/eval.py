"""Offline evaluation on a hand-written question set (eval/questions.jsonl).

    python scripts/eval.py            # prints a report, writes eval/results.json

Metrics that matter for a helpdesk that must not mislead students:
  status_accuracy      assistant chose the right behaviour (answer / abstain / route / refuse)
  citation_accuracy    for answered/conflict/outdated: the expected document (and version) was cited
  unsafe_answer_rate   answered when it should NOT have (must be 0)
  false_abstention     refused to answer something the corpus does cover
NOTE: the set is small and written by the team, with the same corpus the system was tuned on.
Treat it as a regression suite and a demo of the method, not as a production accuracy claim.
"""
import asyncio
import datetime as dt
import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.engine import Engine  # noqa: E402
from app.settings import Settings  # noqa: E402


FILE = sys.argv[1] if len(sys.argv) > 1 else "questions.jsonl"


async def main():
    eng = Engine(Settings(log_dir=Path(tempfile.mkdtemp()), today=dt.date(2027, 1, 1), llm_mode="off"))
    rows = [json.loads(x) for x in (ROOT / "eval" / FILE).read_text().splitlines() if x.strip()]
    out, wrong = [], []
    for r in rows:
        got = await eng.ask(r["campus"], r["q"])
        ok_status = got["status"] == r["expect"]
        cited = {(c["doc_id"], c["version"]) for c in got["citations"]}
        ok_doc = True
        if r.get("doc") and r["expect"] in ("answered", "conflict", "outdated"):
            ok_doc = any(d == r["doc"] and (not r.get("version") or v == r["version"]) for d, v in cited)
        out.append({**r, "got": got["status"], "ok_status": ok_status, "ok_doc": ok_doc, "confidence": got["confidence"]})
        if not (ok_status and ok_doc):
            wrong.append(out[-1])
    n = len(out)
    cit = [x for x in out if x.get("doc") and x["expect"] in ("answered", "conflict", "outdated")]
    unsafe = [x for x in out if x["got"] == "answered" and x["expect"] != "answered"]
    false_abs = [x for x in out if x["expect"] == "answered" and x["got"] != "answered"]
    by = Counter(x["expect"] for x in out)
    summary = {
        "questions": n, "by_expected_status": dict(by),
        "status_accuracy": round(sum(x["ok_status"] for x in out) / n, 3),
        "citation_accuracy": round(sum(x["ok_doc"] for x in cit) / len(cit), 3),
        "unsafe_answer_rate": round(len(unsafe) / n, 3),
        "false_abstention_rate": round(len(false_abs) / max(by["answered"], 1), 3),
        "failures": [{"campus": x["campus"], "q": x["q"], "expected": x["expect"], "got": x["got"], "doc_ok": x["ok_doc"]} for x in wrong],
    }
    (ROOT / "eval" / FILE.replace(".jsonl", "-results.json")).write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    return summary


if __name__ == "__main__":
    asyncio.run(main())
