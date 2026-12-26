from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[2]


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_name: str
    app_host: str
    app_port: int
    database_path: Path
    fundamentals_path: Path
    frontend_dir: Path
    refresh_interval_minutes: int
    enable_live_fetch: bool
    http_timeout_seconds: float
    enable_scheduler: bool
    analysis_path: Path = BASE_DIR / "config" / "ai_analysis.json"


def load_settings() -> Settings:
    db_path = Path(
        os.getenv("DATABASE_PATH", str(BASE_DIR / "data" / "market_monitor.db"))
    )
    fundamentals_path = Path(
        os.getenv(
            "FUNDAMENTALS_PATH",
            str(BASE_DIR / "config" / "ai_fundamentals.json"),
        )
    )
    analysis_path = Path(
        os.getenv(
            "ANALYSIS_PATH",
            str(BASE_DIR / "config" / "ai_analysis.json"),
        )
    )
    frontend_dir = Path(os.getenv("FRONTEND_DIR", str(BASE_DIR / "frontend")))
    return Settings(
        app_name=os.getenv("APP_NAME", "MarketPulse 跨市场指标监控台"),
        app_host=os.getenv("APP_HOST", "0.0.0.0"),
        app_port=int(os.getenv("APP_PORT", "8000")),
        database_path=db_path,
        fundamentals_path=fundamentals_path,
        frontend_dir=frontend_dir,
        refresh_interval_minutes=max(
            5, int(os.getenv("REFRESH_INTERVAL_MINUTES", "60"))
        ),
        enable_live_fetch=_parse_bool(os.getenv("ENABLE_LIVE_FETCH"), True),
        http_timeout_seconds=float(os.getenv("HTTP_TIMEOUT_SECONDS", "6.0")),
        enable_scheduler=_parse_bool(os.getenv("ENABLE_SCHEDULER"), True),
        analysis_path=analysis_path,
    )


settings = load_settings()
