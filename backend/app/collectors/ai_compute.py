from __future__ import annotations

import json
import statistics
from datetime import datetime, timezone
from pathlib import Path

from .base import CollectorResult, HttpClient

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"
FLAGSHIP_KEYWORDS = (
    "claude-3.5-sonnet",
    "claude-3.7",
    "claude-sonnet-4",
    "gpt-4o",
    "gpt-5",
    "o3",
    "gemini-2.5-pro",
    "gemini-2.0-pro",
    "deepseek-r1",
)


def collect_ai_compute(
    client: HttpClient, fundamentals_path: Path, enable_live: bool = True
) -> CollectorResult:
    """Load structured AI/credit fundamentals and fetch OpenRouter public LLM token pricing."""
    res = CollectorResult(source_group="ai_compute")

    # 1. Structured fundamentals (Hyperscaler Capex, TSMC YoY, KR/TW chip exports, H100 hourly, CoreWeave CDS)
    if fundamentals_path.exists():
        try:
            payload = json.loads(fundamentals_path.read_text(encoding="utf-8"))
            series_map = payload.get("series", {})
            for code, meta in series_map.items():
                obs_list = meta.get("observations") or []
                note = meta.get("guidance_note", "")
                for item in obs_list:
                    extra = dict(item.get("extra") or {})
                    if note and "guidance_note" not in extra:
                        extra["guidance_note"] = note
                    res.records.append(
                        {
                            "indicator_code": code,
                            "obs_date": item["date"],
                            "value": float(item["value"]),
                            "source_status": "structured",
                            "extra": extra,
                        }
                    )
                if obs_list:
                    res.structured_indicators.append(code)
        except Exception as exc:
            res.errors["structured_fundamentals"] = str(exc)

    # 2. Live OpenRouter public model pricing index (USD / 1M output tokens)
    if enable_live:
        try:
            data = client.get_json(OPENROUTER_MODELS_URL)
            models = data.get("data") or []
            prices: list[float] = []
            sampled: list[str] = []
            for m in models:
                mid = str(m.get("id", "")).lower()
                if not any(k in mid for k in FLAGSHIP_KEYWORDS):
                    continue
                comp_price = (m.get("pricing") or {}).get("completion")
                if comp_price is None:
                    continue
                per_million = float(comp_price) * 1_000_000.0
                if 0.1 <= per_million <= 150.0:
                    prices.append(per_million)
                    sampled.append(mid)
            if prices:
                median_price = round(statistics.median(prices), 2)
                today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                res.records.append(
                    {
                        "indicator_code": "llm_token_cost_idx",
                        "obs_date": today,
                        "value": median_price,
                        "source_status": "live",
                        "extra": {
                            "sample_count": len(prices),
                            "sample_models": sampled[:6],
                        },
                    }
                )
                res.live_indicators.append("llm_token_cost_idx")
        except Exception as exc:
            res.errors["llm_token_cost_idx"] = str(exc)

    return res
