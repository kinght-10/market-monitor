from __future__ import annotations

import json
import re
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .base import CollectorResult, HttpClient

OPENROUTER_MODELS_URL = "https://openrouter.ai/api/v1/models"

DEFAULT_FLAGSHIP_KEYWORDS = (
    "claude-3.5-sonnet",
    "claude-3.7",
    "claude-sonnet-4",
    "claude-opus-4",
    "gpt-4o",
    "gpt-4.5",
    "gpt-5",
    "openai/o1",
    "openai/o3",
    "openai/o4",
    "gemini-2.0-pro",
    "gemini-2.5-pro",
    "gemini-3",
    "deepseek-r1",
    "deepseek-v3",
    "grok-3",
    "grok-4",
)

# Exclude lightweight / free-tier / router variants using delimiter boundaries (so 'gemini' != 'mini')
NON_FLAGSHIP_PATTERN = re.compile(
    r"(?:^|[-_/:.])(free|exacto|mini|nano|flash|haiku|lite|small|distill|audio|realtime|search-preview)(?:$|[-_/:.])"
)

SNAPSHOT_ARCHIVE_CODES = ("llm_token_cost_idx", "ashare_up_ratio")


def select_flagship_completion_prices(
    models: list[dict[str, Any]],
    keywords: tuple[str, ...] | list[str] = DEFAULT_FLAGSHIP_KEYWORDS,
) -> tuple[list[float], list[str]]:
    """Filter OpenRouter model list to flagship completion prices (USD per 1M output tokens)."""
    kw_list = [str(k).strip().lower() for k in keywords if str(k).strip()]
    prices: list[float] = []
    sampled: list[str] = []
    for m in models:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id", "")).lower()
        if not mid:
            continue
        if NON_FLAGSHIP_PATTERN.search(mid):
            continue
        if not any(k in mid for k in kw_list):
            continue
        comp_price = (m.get("pricing") or {}).get("completion")
        if comp_price is None:
            continue
        try:
            per_million = float(comp_price) * 1_000_000.0
        except (TypeError, ValueError):
            continue
        if 0.1 <= per_million <= 150.0:
            prices.append(per_million)
            sampled.append(mid)
    return prices, sampled


def load_snapshot_history(archive_path: Path) -> list[dict[str, Any]]:
    """Load archived daily single-point live observations (e.g., llm_token_cost_idx, ashare_up_ratio)."""
    if not archive_path.exists():
        return []
    try:
        payload = json.loads(archive_path.read_text(encoding="utf-8"))
        series_map = payload.get("series") or {}
        records: list[dict[str, Any]] = []
        for code, items in series_map.items():
            if code not in SNAPSHOT_ARCHIVE_CODES or not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict) or "date" not in item or "value" not in item:
                    continue
                records.append(
                    {
                        "indicator_code": code,
                        "obs_date": str(item["date"])[:10],
                        "value": float(item["value"]),
                        "source_status": "live",
                        "extra": dict(item.get("extra") or {}),
                    }
                )
        return records
    except Exception:
        return []


def save_snapshot_history(
    series_map: dict[str, list[dict[str, Any]]], archive_path: Path
) -> None:
    """Persist live single-point observations to a lightweight JSON archive alongside SQLite."""
    out_series: dict[str, list[dict[str, Any]]] = {}
    for code in SNAPSHOT_ARCHIVE_CODES:
        live_pts = [
            {
                "date": p["date"],
                "value": p["value"],
                **({"extra": p["extra"]} if p.get("extra") else {}),
            }
            for p in series_map.get(code, [])
            if p.get("source_status") == "live"
        ]
        if live_pts:
            out_series[code] = live_pts[-500:]
    if not out_series:
        return
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    archive_path.write_text(
        json.dumps(
            {
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "series": out_series,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def collect_ai_compute(
    client: HttpClient, fundamentals_path: Path, enable_live: bool = True
) -> CollectorResult:
    """Load structured fundamentals (macro TSF + AI/credit) and fetch OpenRouter public LLM token pricing."""
    res = CollectorResult(source_group="ai_compute")
    flagship_keywords: list[str] = list(DEFAULT_FLAGSHIP_KEYWORDS)

    # 1. Structured fundamentals (CN TSF YoY, Hyperscaler Capex, TSMC YoY, KR/TW chip exports, H100 hourly, CoreWeave CDS)
    if fundamentals_path.exists():
        try:
            payload = json.loads(fundamentals_path.read_text(encoding="utf-8"))
            cfg_kw = payload.get("llm_flagship_keywords")
            if isinstance(cfg_kw, list) and cfg_kw:
                flagship_keywords = [str(k) for k in cfg_kw if str(k).strip()]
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
            prices, sampled = select_flagship_completion_prices(models, flagship_keywords)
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
                            "sample_models": sampled[:8],
                        },
                    }
                )
                res.live_indicators.append("llm_token_cost_idx")
        except Exception as exc:
            res.errors["llm_token_cost_idx"] = str(exc)

    return res
