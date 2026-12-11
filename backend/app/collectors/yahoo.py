from __future__ import annotations

from datetime import datetime, timezone
from urllib.parse import quote

from .base import CollectorResult, HttpClient

YAHOO_CHART_URL = (
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=2y&interval=1d"
)


def _fetch_yahoo_closes(client: HttpClient, symbol: str) -> dict[str, float]:
    url = YAHOO_CHART_URL.format(symbol=quote(symbol, safe=""))
    payload = client.get_json(url)
    chart = payload.get("chart", {})
    results = chart.get("result") or []
    if not results:
        raise RuntimeError(f"Empty Yahoo result for {symbol}")
    item = results[0]
    timestamps = item.get("timestamp") or []
    quotes = ((item.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quotes.get("close") or []
    out: dict[str, float] = {}
    for ts, close in zip(timestamps, closes):
        if close is None:
            continue
        dt = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        out[dt] = float(close)
    return out


def _build_equal_weight_index(
    series_list: list[dict[str, float]], base_value: float = 100.0
) -> list[tuple[str, float]]:
    valid = [s for s in series_list if len(s) >= 20]
    if not valid:
        return []
    common_dates = sorted(set.intersection(*(set(s.keys()) for s in valid)))
    if not common_dates:
        return []
    base_date = common_dates[0]
    bases = [s[base_date] for s in valid]
    if any(b <= 0 for b in bases):
        return []
    out: list[tuple[str, float]] = []
    for dt in common_dates:
        avg_rel = sum(s[dt] / b for s, b in zip(valid, bases)) / len(valid)
        out.append((dt, round(avg_rel * base_value, 2)))
    return out


def collect_yahoo(client: HttpClient) -> CollectorResult:
    """Fetch global market, commodity, bank, BDC, and US AI compute tickers from Yahoo Finance."""
    res = CollectorResult(source_group="yahoo")

    direct_symbols: dict[str, str] = {
        "dxy": "DX-Y.NYB",
        "usdcnh": "CNH=F",
        "brent_crude": "BZ=F",
        "gold_spot": "GC=F",
        "vix": "^VIX",
        "sox_index": "^SOX",
        "nvda_price": "NVDA",
    }

    fetched_raw: dict[str, dict[str, float]] = {}

    for code, sym in direct_symbols.items():
        try:
            closes = _fetch_yahoo_closes(client, sym)
            fetched_raw[sym] = closes
            if closes:
                for dt, val in sorted(closes.items()):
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

    # Extra symbols needed for derived metrics
    extra_symbols = ["HG=F", "^GSPC", "^BKX", "KRE", "BIZD", "ARCC", "OBDC", "TSM", "AVGO", "VRT"]
    for sym in extra_symbols:
        try:
            fetched_raw[sym] = _fetch_yahoo_closes(client, sym)
        except Exception as exc:
            res.errors[f"raw:{sym}"] = str(exc)

    # Copper / Gold ratio * 1000
    if "HG=F" in fetched_raw and "GC=F" in fetched_raw:
        copper, gold = fetched_raw["HG=F"], fetched_raw["GC=F"]
        common = sorted(set(copper.keys()) & set(gold.keys()))
        if common:
            for dt in common:
                if gold[dt] > 0:
                    res.records.append(
                        {
                            "indicator_code": "copper_gold_ratio",
                            "obs_date": dt,
                            "value": round((copper[dt] / gold[dt]) * 1000.0, 4),
                            "source_status": "live",
                        }
                    )
            res.live_indicators.append("copper_gold_ratio")

    # KBW Bank Index vs S&P 500 1-Month (20 trading day) excess return (pct)
    if "^BKX" in fetched_raw and "^GSPC" in fetched_raw:
        bkx, spx = fetched_raw["^BKX"], fetched_raw["^GSPC"]
        kre = fetched_raw.get("KRE", {})
        common = sorted(set(bkx.keys()) & set(spx.keys()))
        if len(common) > 21:
            for i in range(20, len(common)):
                dt, prev_dt = common[i], common[i - 20]
                bkx_ret = (bkx[dt] / bkx[prev_dt] - 1.0) * 100.0
                spx_ret = (spx[dt] / spx[prev_dt] - 1.0) * 100.0
                rel = bkx_ret - spx_ret
                extra = {
                    "bkx_1m_pct": round(bkx_ret, 2),
                    "spx_1m_pct": round(spx_ret, 2),
                }
                if dt in kre and prev_dt in kre and kre[prev_dt] > 0:
                    extra["kre_1m_pct"] = round((kre[dt] / kre[prev_dt] - 1.0) * 100.0, 2)
                res.records.append(
                    {
                        "indicator_code": "kbw_spx_rel_1m",
                        "obs_date": dt,
                        "value": round(rel, 2),
                        "source_status": "live",
                        "extra": extra,
                    }
                )
            res.live_indicators.append("kbw_spx_rel_1m")

    # Private credit BDC basket (BIZD / ARCC / OBDC equal-weight index, normalized to 100 at 1Y high/start)
    bdc_series = [fetched_raw[s] for s in ("BIZD", "ARCC", "OBDC") if s in fetched_raw]
    bdc_idx = _build_equal_weight_index(bdc_series, base_value=100.0)
    if bdc_idx:
        for dt, val in bdc_idx:
            res.records.append(
                {
                    "indicator_code": "private_credit_bdc",
                    "obs_date": dt,
                    "value": val,
                    "source_status": "live",
                }
            )
        res.live_indicators.append("private_credit_bdc")

    # US AI Infra equal-weight basket (NVDA / TSM / AVGO / VRT)
    ai_series = [fetched_raw[s] for s in ("NVDA", "TSM", "AVGO", "VRT") if s in fetched_raw]
    ai_idx = _build_equal_weight_index(ai_series, base_value=100.0)
    if ai_idx:
        for dt, val in ai_idx:
            res.records.append(
                {
                    "indicator_code": "ai_infra_basket_us",
                    "obs_date": dt,
                    "value": val,
                    "source_status": "live",
                }
            )
        res.live_indicators.append("ai_infra_basket_us")

    return res
