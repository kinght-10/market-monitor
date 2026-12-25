from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone

from .base import CollectorResult, HttpClient

# Adding cosd=<YYYY-MM-DD> restricts FRED CSV generation to recent years (fast <1s response)
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}&cosd={cosd}"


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


def collect_fred_vix_fallback(
    client: HttpClient, lookback_days: int = 560
) -> CollectorResult:
    """Fallback CBOE VIX via FRED VIXCLS when Eastmoney and Yahoo Finance fail."""
    res = CollectorResult(source_group="fred_fallback")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    try:
        url = FRED_CSV_URL.format(series_id="VIXCLS", cosd=cutoff)
        parsed = _parse_fred_csv(client.get_text(url))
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
    """Fetch free public FRED CSV series without requiring any API key."""
    res = CollectorResult(source_group="fred")
    now_utc = datetime.now(timezone.utc)
    cutoff = (now_utc - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    yoy_cosd = (now_utc - timedelta(days=lookback_days + 400)).strftime("%Y-%m-%d")

    direct_specs: list[tuple[str, str, float]] = [
        ("DGS10", "us_10y_yield", 1.0),
        ("T10Y2Y", "us_10y_2y_spread", 100.0),  # % -> bp
        ("UNRATE", "us_unrate", 1.0),
        ("SAHMREALTIME", "us_sahm_rule", 1.0),
        ("BAMLH0A0HYM2", "us_hy_oas", 100.0),  # % -> bp
        ("NFCI", "us_nfci", 1.0),
    ]

    for series_id, code, multiplier in direct_specs:
        try:
            url = FRED_CSV_URL.format(series_id=series_id, cosd=cutoff)
            text = client.get_text(url)
            parsed = _parse_fred_csv(text)
            filtered = [(d, v * multiplier) for d, v in parsed if d >= cutoff]
            if filtered:
                for dt, val in filtered:
                    res.records.append(
                        {
                            "indicator_code": code,
                            "obs_date": dt,
                            "value": round(val, 4),
                            "source_status": "live",
                        }
                    )
                res.live_indicators.append(code)
        except Exception as exc:
            res.errors[code] = str(exc)

    # US CPI YoY from CPIAUCSL index
    try:
        text = client.get_text(FRED_CSV_URL.format(series_id="CPIAUCSL", cosd=yoy_cosd))
        parsed = _parse_fred_csv(text)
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
        if yoy_points:
            for dt, val in yoy_points:
                res.records.append(
                    {
                        "indicator_code": "us_cpi_yoy",
                        "obs_date": dt,
                        "value": round(val, 2),
                        "source_status": "live",
                    }
                )
            res.live_indicators.append("us_cpi_yoy")
    except Exception as exc:
        res.errors["us_cpi_yoy"] = str(exc)

    # US Initial Claims 4-week moving average (in thousands) from ICSA
    try:
        text = client.get_text(FRED_CSV_URL.format(series_id="ICSA", cosd=yoy_cosd))
        parsed = _parse_fred_csv(text)
        if len(parsed) >= 4:
            ma_points: list[tuple[str, float, float]] = []
            for idx in range(3, len(parsed)):
                dt = parsed[idx][0]
                if dt < cutoff:
                    continue
                window = [parsed[j][1] / 1000.0 for j in range(idx - 3, idx + 1)]
                ma_points.append((dt, sum(window) / 4.0, parsed[idx][1] / 1000.0))
            if ma_points:
                for dt, ma_val, raw_k in ma_points:
                    res.records.append(
                        {
                            "indicator_code": "us_initial_claims",
                            "obs_date": dt,
                            "value": round(ma_val, 1),
                            "source_status": "live",
                            "extra": {"latest_week_k": round(raw_k, 1)},
                        }
                    )
                res.live_indicators.append("us_initial_claims")
    except Exception as exc:
        res.errors["us_initial_claims"] = str(exc)

    return res
