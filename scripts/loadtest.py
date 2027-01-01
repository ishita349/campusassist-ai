"""Spike load test (open-loop: requests arrive on a fixed schedule whether or not
earlier ones finished, like real students refreshing on fee-deadline day).

    python scripts/loadtest.py all                 # spawns a server per scenario, ~2.5 min
    python scripts/loadtest.py cache_prewarmed --rps 200 --duration 20

Scenarios
  no_cache           every request runs retrieval + LLM (baseline)
  cache_cold         version-aware cache + single-flight, nothing pre-warmed
  cache_prewarmed    as above, top FAQs pre-warmed at startup (default config)
  llm_outage         prewarmed, AI provider down for the whole spike
  retrieval_outage   prewarmed, retrieval/index down for the whole spike

ASSUMPTIONS (simulated, not measured against a real provider):
  LLM latency 400 ms per call, 8 concurrent calls allowed (=20 generations/s),
  2 s timeout -> extractive fallback. One uvicorn worker, client on the same machine.
Workload: 80% head (top FAQs, Zipf), 15% long tail (random 2-3 term combinations,
mostly unique cache keys), 5% unresolvable (each creates a routing ticket).
"""
import argparse
import asyncio
import json
import os
import random
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
TERMS = ["hostel", "fee", "deadline", "scholarship", "marksheet", "transport pass", "registration", "attendance", "refund",
         "revaluation", "transcript", "contact email", "documents required", "late fee", "credits", "deposit", "allotment",
         "installment", "results", "withdrawal", "appeal", "complaint", "transport fee", "hostel deposit"]

SCENARIOS = {
    "no_cache": {"env": {"CA_CACHE": "off"}, "chaos": {}},
    "cache_cold": {"env": {"CA_PREWARM": "off"}, "chaos": {}},
    "cache_prewarmed": {"env": {}, "chaos": {}},
    "llm_outage": {"env": {}, "chaos": {"llm": True}},
    "retrieval_outage": {"env": {}, "chaos": {"retrieval": True}},
}


def build_workload(n: int, seed: int = 7):
    rnd = random.Random(seed)
    head = json.loads((ROOT / "data" / "faq_seed.json").read_text())["questions"]
    weights = [1 / (i + 1) for i in range(len(head))]
    out = []
    for i in range(n):
        r = rnd.random()
        if r < 0.80:
            h = rnd.choices(head, weights)[0]
            out.append((h["campus"], h["q"]))
        elif r < 0.95:
            out.append((rnd.choice(["north", "south"]), " ".join(rnd.sample(TERMS, rnd.choice([2, 3])))))
        else:
            out.append((rnd.choice(["north", "south"]), f"lost umbrella near block {rnd.randint(1, 9999)} zebra{i}"))
    return out


def pct(xs, p):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(p / 100 * len(xs)))], 1) if xs else 0


async def run_load(url: str, rps: int, duration: int):
    total = rps * duration
    work = build_workload(total)
    lat, res, errors = [], [], Counter()
    async with httpx.AsyncClient(base_url=url, timeout=30, limits=httpx.Limits(max_connections=1000)) as client:
        async def fire(i, campus, q):
            t = time.perf_counter()
            try:
                r = await client.post("/api/ask", json={"campus": campus, "question": q, "student_id": f"s{i}"})
                ms = (time.perf_counter() - t) * 1000
                if r.status_code != 200:
                    errors[f"http_{r.status_code}"] += 1
                    return
                lat.append(ms)
                res.append(r.json())
            except Exception as e:
                errors[type(e).__name__] += 1

        t0 = time.perf_counter()
        tasks = []
        for i, (c, q) in enumerate(work):
            await asyncio.sleep(max(0, t0 + i / rps - time.perf_counter()))
            tasks.append(asyncio.create_task(fire(i, c, q)))
        await asyncio.gather(*tasks)
        wall = time.perf_counter() - t0
        metrics = (await client.get("/metrics")).json()
    return {
        "offered_rps": rps, "duration_s": duration, "requests": total, "completed": len(res),
        "achieved_rps": round(len(res) / wall, 1), "errors": dict(errors), "error_rate": round(sum(errors.values()) / total, 4),
        "latency_ms": {"p50": pct(lat, 50), "p95": pct(lat, 95), "p99": pct(lat, 99), "max": round(max(lat), 1) if lat else 0},
        "status": dict(Counter(r["status"] for r in res)), "mode": dict(Counter(r["mode"] for r in res)),
        "tier": dict(Counter(r["tier"] for r in res)), "cache": dict(Counter(r["cache"] for r in res)),
        "llm_calls": metrics["llm"]["calls"], "llm_failures": metrics["llm"]["failures"],
        "breaker_trips": metrics["llm"]["breaker_trips"], "tickets": metrics["tickets"]["by_status"],
    }


def run_scenario(name: str, rps: int, duration: int, port: int):
    sc = SCENARIOS[name]
    env = {**os.environ, "CA_NOW": "2027-01-01", "CA_LOG_DIR": tempfile.mkdtemp(), "CA_LLM": "mock",
           "CA_LLM_MOCK_LATENCY_MS": "400", "CA_LLM_CONCURRENCY": "8", "CA_LLM_TIMEOUT_S": "2.0", **sc["env"]}
    srv = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"],
                           cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    try:
        for _ in range(100):
            try:
                if httpx.get(url + "/health", timeout=1).status_code == 200:
                    break
            except Exception:
                time.sleep(0.2)
        if sc["chaos"]:
            httpx.post(url + "/admin/chaos", json=sc["chaos"], headers={"X-Role": "admin", "X-Campus": "north"})
        return asyncio.run(run_load(url, rps, duration))
    finally:
        srv.terminate()
        srv.wait(timeout=10)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("scenario", choices=["all", *SCENARIOS])
    ap.add_argument("--rps", type=int, default=150)
    ap.add_argument("--duration", type=int, default=20)
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    names = list(SCENARIOS) if a.scenario == "all" else [a.scenario]
    results = {}
    for n in names:
        print(f"== {n} ...", flush=True)
        results[n] = run_scenario(n, a.rps, a.duration, a.port)
        r = results[n]
        print(f"   achieved {r['achieved_rps']} rps | errors {r['error_rate']*100:.1f}% | p50 {r['latency_ms']['p50']} ms  p95 {r['latency_ms']['p95']} ms  p99 {r['latency_ms']['p99']} ms")
        print(f"   cache {r['cache']} | mode {r['mode']} | tier {r['tier']} | llm_calls {r['llm_calls']}", flush=True)
    (ROOT / "eval" / "loadtest-results.json").write_text(json.dumps(results, indent=2))
