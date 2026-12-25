from __future__ import annotations

import csv
import io
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import Any

from .base import CollectorResult, HttpClient

# Adding cosd=<YYYY-MM-DD> restricts FRED CSV generation to recent years
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={cosd}"
FRED_API_URL = (
    "https://api.stlouisfed.org/fred/series/observations"
    "?series_id={series_id}&observation_start={cosd}&api_key={api_key}&file_type=json"
)
FRED_CSV_HEADERS = {"Accept": "text/csv,text/plain,*/*"}
FRED_MIN_READ_TIMEOUT = 25.0


def _parse_fred_csv(text: str) -> list[tuple[str, float]]:
    rows: list[tuple[str, float]] = []
    reader = csv.reader(io.StringIO(text))
    next(reader, None)  # header
    for parts in reader:
        if len(parts) < 2:
            continue
        dt, raw = parts[0].strip(), parts[1].strip()
        if not dt or not raw or raw == ".":
            continue
        try:
            rows.append((dt, float(raw)))
        except ValueError:
            continue
    return rows


def _parse_fred_api_json(payload: dict[str, Any]) -> list[tuple[str, float]]:
    rows: list[tuple[str, float]] = []
    for obs in payload.get("observations") or []:
        if not isinstance(obs, dict):
            continue
        dt = str(obs.get("date") or "").strip()
        raw = str(obs.get("value") or "").strip()
        if not dt or not raw or raw == ".":
            continue
        try:
            rows.append((dt, float(raw)))
        except ValueError:
            continue
    return rows


def _fetch_fred_series(
    client: HttpClient,
    series_id: str,
    cosd: str,
    api_key: str | None = None,
) -> list[tuple[str, float]]:
    req_timeout = max(FRED_MIN_READ_TIMEOUT, float(getattr(client, "timeout_seconds", 12.0)))
    key = api_key if api_key is not None else os.getenv("FRED_API_KEY", "").strip()
    if key:
        url = FRED_API_URL.format(series_id=series_id, cosd=cosd, api_key=key)
        try:
            payload = client.get_json(url, timeout=req_timeout)
        except TypeError:
            payload = client.get_json(url)
        return _parse_fred_api_json(payload)

    url = FRED_CSV_URL.format(series_id=series_id, cosd=cosd)
    try:
        text = client.get_text(url, headers=FRED_CSV_HEADERS, timeout=req_timeout)
    except TypeError:
        text = client.get_text(url, headers=FRED_CSV_HEADERS)
    return _parse_fred_csv(text)


def collect_fred_vix_fallback(
    client: HttpClient, lookback_days: int = 560
) -> CollectorResult:
    """Fallback CBOE VIX via FRED VIXCLS when Cboe CDN, Eastmoney, and Yahoo fail."""
    res = CollectorResult(source_group="fred_fallback")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    try:
        parsed = _fetch_fred_series(client, "VIXCLS", cutoff)
        filtered = [(d, v) for d, v in parsed if d >= cutoff and v > 0]
        if filtered:
            for dt, val in filtered:
                res.records.append(
                    {
                        "indicator_code": "vix",
                        "obs_date": dt,
                        "value": round(val, 2),
                        "source_status": "live",
                        "extra": {"fallback_source": "FRED VIXCLS"},
                    }
                )
            res.live_indicators.append("vix")
    except Exception as exc:
        res.errors["vix"] = str(exc)
    return res


def collect_fred(client: HttpClient, lookback_days: int = 560) -> CollectorResult:
    """Fetch public FRED series in parallel (uses FRED_API_KEY JSON API if set, else CSV)."""
    res = CollectorResult(source_group="fred")
    now_utc = datetime.now(timezone.utc)
    cutoff = (now_utc - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    yoy_cosd = (now_utc - timedelta(days=lookback_days + 400)).strftime("%Y-%m-%d")
    api_key = os.getenv("FRED_API_KEY", "").strip()

    direct_specs: list[tuple[str, str, float]] = [
        ("DGS10", "us_10y_yield", 1.0),
        ("T10Y2Y", "us_10y_2y_spread", 100.0),  # % -> bp
        ("UNRATE", "us_unrate", 1.0),
        ("SAHMREALTIME", "us_sahm_rule", 1.0),
        ("BAMLH0A0HYM2", "us_hy_oas", 100.0),  # % -> bp
        ("NFCI", "us_nfci", 1.0),
    ]

    def _fetch_direct(series_id: str, code: str, multiplier: float) -> tuple[str, list[dict[str, Any]]]:
        parsed = _fetch_fred_series(client, series_id, cutoff, api_key=api_key)
        filtered = [(d, v * multiplier) for d, v in parsed if d >= cutoff]
        if not filtered:
            raise RuntimeError(f"Empty FRED series {series_id}")
        recs = [
            {
                "indicator_code": code,
                "obs_date": dt,
                "value": round(val, 4),
                "source_status": "live",
            }
            for dt, val in filtered
        ]
        return code, recs

    def _fetch_cpi_yoy() -> tuple[str, list[dict[str, Any]]]:
        parsed = _fetch_fred_series(client, "CPIAUCSL", yoy_cosd, api_key=api_key)
        by_ym = {d[:7]: v for d, v in parsed}
        yoy_points: list[tuple[str, float]] = []
        for dt, val in parsed:
            if dt < cutoff:
                continue
            y, m = int(dt[:4]), int(dt[5:7])
            prev_key = f"{y - 1:04d}-{m:02d}"
            prev_val = by_ym.get(prev_key)
            if prev_val and prev_val > 0:
                yoy_points.append((dt, (val / prev_val - 1.0) * 100.0))
        if not yoy_points:
            raise RuntimeError("Empty FRED CPIAUCSL YoY points")
        recs = [
            {
                "indicator_code": "us_cpi_yoy",
                "obs_date": dt,
                "value": round(val, 2),
                "source_status": "live",
            }
            for dt, val in yoy_points
        ]
        return "us_cpi_yoy", recs

    def _fetch_initial_claims() -> tuple[str, list[dict[str, Any]]]:
        parsed = _fetch_fred_series(client, "ICSA", yoy_cosd, api_key=api_key)
        if len(parsed) < 4:
            raise RuntimeError("Insufficient FRED ICSA observations")
        ma_points: list[tuple[str, float, float]] = []
        for idx in range(3, len(parsed)):
            dt = parsed[idx][0]
            if dt < cutoff:
                continue
            window = [parsed[j][1] / 1000.0 for j in range(idx - 3, idx + 1)]
            ma_points.append((dt, sum(window) / 4.0, parsed[idx][1] / 1000.0))
        if not ma_points:
            raise RuntimeError("Empty FRED ICSA 4WMA points")
        recs = [
            {
                "indicator_code": "us_initial_claims",
                "obs_date": dt,
                "value": round(ma_val, 1),
                "source_status": "live",
                "extra": {"latest_week_k": round(raw_k, 1)},
            }
            for dt, ma_val, raw_k in ma_points
        ]
        return "us_initial_claims", recs

    with ThreadPoolExecutor(max_workers=4) as executor:
        futures: dict[Any, str] = {}
        for series_id, code, multiplier in direct_specs:
            futures[executor.submit(_fetch_direct, series_id, code, multiplier)] = code
        futures[executor.submit(_fetch_cpi_yoy)] = "us_cpi_yoy"
        futures[executor.submit(_fetch_initial_claims)] = "us_initial_claims"

        for fut in as_completed(futures):
            code = futures[fut]
            try:
                _, recs = fut.result()
                if recs:
                    res.records.extend(recs)
                    res.live_indicators.append(code)
            except Exception as exc:
                res.errors[code] = str(exc)

    return res

