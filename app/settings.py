"""Runtime settings. Everything can be overridden with environment variables."""
from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _today_from_env() -> dt.date | None:
    v = os.getenv("CA_NOW")
    return dt.date.fromisoformat(v) if v else None


@dataclass
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.getenv("CA_DATA_DIR", ROOT / "data")))
    log_dir: Path = field(default_factory=lambda: Path(os.getenv("CA_LOG_DIR", ROOT / "logs")))
    # Fixed "today" for demos/tests. None means the real date.
    today: dt.date | None = field(default_factory=_today_from_env)
    campuses: tuple = ("north", "south")

    # Retrieval thresholds (tuned on eval/questions.jsonl)
    min_coverage: float = 0.6
    min_score: float = 1.5

    # Cache
    cache_ttl_s: float = float(os.getenv("CA_CACHE_TTL", "900"))
    fallback_cache_ttl_s: float = 60.0
    cache_max_entries: int = 5000
    cache_enabled: bool = field(default_factory=lambda: os.getenv("CA_CACHE", "on") != "off")
    prewarm: bool = field(default_factory=lambda: os.getenv("CA_PREWARM", "on") != "off")

    # LLM: mock (offline simulator) | anthropic | off (extractive only)
    llm_mode: str = field(default_factory=lambda: os.getenv("CA_LLM", "mock"))
    llm_model: str = field(default_factory=lambda: os.getenv("CA_LLM_MODEL", "claude-sonnet-5-5"))
    llm_timeout_s: float = float(os.getenv("CA_LLM_TIMEOUT_S", "2.0"))
    llm_concurrency: int = int(os.getenv("CA_LLM_CONCURRENCY", "8"))
    llm_mock_latency_ms: float = float(os.getenv("CA_LLM_MOCK_LATENCY_MS", "0"))
    breaker_threshold: int = 5
    breaker_cooldown_s: float = 10.0

    # Routing
    max_dispatch_attempts: int = 5
    dispatch_interval_s: float = 2.0

    # Demo controls (chaos toggles, reload). Disable in production.
    demo_mode: bool = field(default_factory=lambda: os.getenv("CA_DEMO_MODE", "1") == "1")

    audit_salt: str = field(default_factory=lambda: os.getenv("CA_AUDIT_SALT", "change-me"))

    def get_today(self) -> dt.date:
        return self.today or dt.date.today()
