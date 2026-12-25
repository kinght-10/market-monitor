from __future__ import annotations

import csv
import io
from datetime import datetime, timezone
from urllib.parse import quote

from .base import CollectorResult, HttpClient

YAHOO_CHART_URLS = (
    "https://query2.finance.yahoo.com/v8/finance/chart/{symbol}?range=5y&interval=1d",
    "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=5y&interval=1d",
)

EM_GLOBAL_KLINE_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
    "&fields2=f51,f52,f53,f54,f55,f56,f57,f59"
    "&klt=101&fqt=1&end=20500101&lmt=520"
)

STOOQ_CSV_URL = "https://stooq.com/q/d/l/?s={sym}&i=d"
CBOE_VIX_CSV_URL = "https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv"

HISTORY_MIN_DATE = "2024-06-01"
DEFAULT_BASKET_ANCHOR_DATE = "2025-06-02"

# Free zero-rate-limit Eastmoney & Stooq fallbacks when Yahoo rate-limits cloud runner IPs (HTTP 429)
EM_FALLBACK_SECIDS: dict[str, list[str]] = {
    "DX-Y.NYB": ["100.UDI"],
    "CNH=F": ["133.USDCNH"],
    "BZ=F": ["112.B00Y"],
    "GC=F": ["101.GC00Y"],
    "HG=F": ["101.HG00Y"],
    "^VIX": ["100.VIX"],
    "^GSPC": ["100.SPX"],
    "^SOX": ["100.SOX"],
    "^BKX": ["100.BKX"],
    "KBWB": ["105.KBWB", "107.KBWB"],
    "NVDA": ["105.NVDA"],
    "TSM": ["106.TSM"],
    "AVGO": ["105.AVGO"],
    "VRT": ["106.VRT"],
    "KRE": ["107.KRE"],
    "BIZD": ["107.BIZD"],
    "ARCC": ["105.ARCC"],
    "OBDC": ["106.OBDC"],
}

STOOQ_FALLBACK_SYMS: dict[str, str] = {
    "DX-Y.NYB": "dx.f",
    "CNH=F": "usdcnh",
    "BZ=F": "cb.f",
    "GC=F": "gc.f",
    "HG=F": "hg.f",
    "^GSPC": "^spx",
    "^SOX": "^sox",
    "KBWB": "kbwb.us",
    "NVDA": "nvda.us",
    "TSM": "tsm.us",
    "AVGO": "avgo.us",
    "VRT": "vrt.us",
    "KRE": "kre.us",
    "BIZD": "bizd.us",
    "ARCC": "arcc.us",
    "OBDC": "obdc.us",
}


def parse_cboe_vix_csv(text: str, min_date: str = HISTORY_MIN_DATE) -> dict[str, float]:
    """Parse official Cboe VIX_History.csv (MM/DD/YYYY,OPEN,HIGH,LOW,CLOSE) into {YYYY-MM-DD: close}."""
    reader = csv.reader(io.StringIO(text))
    next(reader, None)  # header
    out: dict[str, float] = {}
    for parts in reader:
        if len(parts) < 5:
            continue
        raw_dt, raw_close = parts[0].strip(), parts[4].strip()
        if not raw_dt or not raw_close:
            continue
        if "/" in raw_dt:
            segs = raw_dt.split("/")
            if len(segs) != 3:
                continue
            try:
                dt = f"{int(segs[2]):04d}-{int(segs[0]):02d}-{int(segs[1]):02d}"
            except ValueError:
                continue
        elif len(raw_dt) >= 10 and raw_dt[4] == "-" and raw_dt[7] == "-":
            dt = raw_dt[:10]
        else:
            continue
        if dt < min_date:
            continue
        try:
            val = float(raw_close)
            if val > 0:
                out[dt] = val
        except ValueError:
            continue
    return out


def _fetch_cboe_vix_closes(client: HttpClient) -> dict[str, float]:
    text = client.get_text(CBOE_VIX_CSV_URL, headers={"Accept": "text/csv,text/plain,*/*"})
    return parse_cboe_vix_csv(text)


def _fetch_em_global_closes(client: HttpClient, secid: str) -> dict[str, float]:
    payload = client.get_json(EM_GLOBAL_KLINE_URL.format(secid=secid))
    klines = ((payload.get("data") or {}).get("klines")) or []
    out: dict[str, float] = {}
    for line in klines:
        parts = line.split(",")
        if len(parts) < 3:
            continue
        if parts[0] < HISTORY_MIN_DATE:
            continue
        try:
            val = float(parts[2])
            if val > 0:
                out[parts[0]] = val
        except ValueError:
            continue
    return out


def _fetch_stooq_closes(client: HttpClient, sym: str) -> dict[str, float]:
    text = client.get_text(STOOQ_CSV_URL.format(sym=quote(sym, safe="")))
    reader = csv.reader(io.StringIO(text))
    next(reader, None)
    out: dict[str, float] = {}
    for parts in reader:
        if len(parts) < 5:
            continue
        dt, close = parts[0].strip(), parts[4].strip()
        if dt < HISTORY_MIN_DATE:
            continue
        try:
            val = float(close)
            if val > 0:
                out[dt] = val
        except ValueError:
            continue
    return out


def _fetch_yahoo_only(client: HttpClient, symbol: str) -> dict[str, float]:
    last_exc: Exception | None = None
    for tmpl in YAHOO_CHART_URLS:
        try:
            url = tmpl.format(symbol=quote(symbol, safe=""))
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
                if dt < HISTORY_MIN_DATE:
                    continue
                out[dt] = float(close)
            if out:
                return out
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(str(last_exc or f"Failed Yahoo fetch for {symbol}"))


def _fetch_global_closes(client: HttpClient, symbol: str) -> dict[str, float]:
    """Fetch global market closes with resilient Cboe(VIX) -> Eastmoney -> Stooq -> Yahoo waterfall."""
    errors: list[str] = []

    # 0. Official Cboe CDN for ^VIX (fast, zero rate-limit)
    if symbol == "^VIX":
        try:
            out = _fetch_cboe_vix_closes(client)
            if len(out) >= 10:
                return out
            errors.append("cboe: insufficient rows")
        except Exception as exc:
            errors.append(f"cboe: {exc}")

    # 1. Eastmoney Global Kline (fast, zero 429 on GitHub Actions)
    for secid in EM_FALLBACK_SECIDS.get(symbol, []):
        try:
            out = _fetch_em_global_closes(client, secid)
            if len(out) >= 10:
                return out
        except Exception as exc:
            errors.append(f"em({secid}): {exc}")

    # 2. Stooq public CSV (avoids unnecessary Yahoo 429 on cloud IPs)
    stooq_sym = STOOQ_FALLBACK_SYMS.get(symbol)
    if stooq_sym:
        try:
            out = _fetch_stooq_closes(client, stooq_sym)
            if len(out) >= 10:
                return out
        except Exception as exc:
            errors.append(f"stooq({stooq_sym}): {exc}")

    # 3. Yahoo Finance Chart API fallback
    try:
        out = _fetch_yahoo_only(client, symbol)
        if len(out) >= 10:
            return out
    except Exception as exc:
        errors.append(f"yahoo: {exc}")

    raise RuntimeError("; ".join(errors) or f"No data for {symbol}")


def _build_equal_weight_index(
    series_list: list[dict[str, float]],
    base_value: float = 100.0,
    anchor_date: str = DEFAULT_BASKET_ANCHOR_DATE,
) -> tuple[list[tuple[str, float]], str | None]:
    """Build equal-weight index anchored to the first common date >= anchor_date to avoid rolling drift."""
    valid = [s for s in series_list if len(s) >= 20]
    if not valid:
        return [], None
    common_dates = sorted(set.intersection(*(set(s.keys()) for s in valid)))
    if not common_dates:
        return [], None
    base_date = next((dt for dt in common_dates if dt >= anchor_date), common_dates[0])
    bases = [s[base_date] for s in valid]
    if any(b <= 0 for b in bases):
        return [], None
    out: list[tuple[str, float]] = []
    for dt in common_dates:
        avg_rel = sum(s[dt] / b for s, b in zip(valid, bases)) / len(valid)
        out.append((dt, round(avg_rel * base_value, 2)))
    return out, base_date


def collect_yahoo_us10y_fallback(client: HttpClient) -> CollectorResult:
    """Fallback US 10Y Treasury Yield via Yahoo ^TNX or Stooq 10usy.b when FRED and Eastmoney fail."""
    res = CollectorResult(source_group="yahoo_fallback")
    errors: list[str] = []
    closes: dict[str, float] = {}
    fb_label = "Yahoo ^TNX"

    try:
        closes = _fetch_yahoo_only(client, "^TNX")
    except Exception as exc:
        errors.append(f"yahoo: {exc}")

    if not closes:
        try:
            closes = _fetch_stooq_closes(client, "10usy.b")
            fb_label = "Stooq 10usy.b"
        except Exception as exc:
            errors.append(f"stooq: {exc}")

    if closes:
        for dt, raw_val in sorted(closes.items()):
            # Yahoo ^TNX quotes yield * 10 (e.g., 42.5 -> 4.25%); Stooq 10usy.b quotes yield directly (4.25)
            val = raw_val / 10.0 if raw_val > 20.0 else raw_val
            if 0.0 < val < 20.0:
                res.records.append(
                    {
                        "indicator_code": "us_10y_yield",
                        "obs_date": dt,
                        "value": round(val, 4),
                        "source_status": "live",
                        "extra": {"fallback_source": fb_label},
                    }
                )
        if res.records:
            res.live_indicators.append("us_10y_yield")
            return res

    res.errors["us_10y_yield"] = "; ".join(errors) or "Empty US 10Y yield fallback"
    return res


def collect_yahoo(client: HttpClient) -> CollectorResult:
    """Fetch global market, Brent crude, gold/copper, bank, BDC, and US AI compute tickers."""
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
            closes = _fetch_global_closes(client, sym)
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

    extra_symbols = ["HG=F", "^GSPC", "^BKX", "KRE", "BIZD", "ARCC", "OBDC", "TSM", "AVGO", "VRT"]
    for sym in extra_symbols:
        try:
            fetched_raw[sym] = _fetch_global_closes(client, sym)
        except Exception as exc:
            res.errors[f"raw:{sym}"] = str(exc)

    # If ^BKX index fails (e.g., EM empty + Yahoo 429), use KBWB ETF (tracks ^BKX 1:1 in % return)
    bank_series = fetched_raw.get("^BKX")
    bank_proxy: str | None = None
    if not bank_series:
        try:
            kbwb_closes = _fetch_global_closes(client, "KBWB")
            if len(kbwb_closes) > 21:
                bank_series = kbwb_closes
                bank_proxy = "KBWB"
                res.errors.pop("raw:^BKX", None)
        except Exception as exc:
            res.errors["raw:KBWB"] = str(exc)

    # Copper / Gold ratio * 1000
    if "HG=F" in fetched_raw and "GC=F" in fetched_raw:
        copper, gold = fetched_raw["HG=F"], fetched_raw["GC=F"]
        common = sorted(set(copper.keys()) & set(gold.keys()))
        if common:
            for dt in common:
                if gold[dt] > 0:
                    # Normalize copper unit if quoted in USD/lb (~4.5) vs cents/lb (~450)
                    c_val = copper[dt] / 100.0 if copper[dt] > 50 else copper[dt]
                    res.records.append(
                        {
                            "indicator_code": "copper_gold_ratio",
                            "obs_date": dt,
                            "value": round((c_val / gold[dt]) * 1000.0, 4),
                            "source_status": "live",
                        }
                    )
            res.live_indicators.append("copper_gold_ratio")

    # KBW Bank Index (or KBWB ETF proxy) vs S&P 500 1-Month (20 trading day) excess return (pct)
    if bank_series and "^GSPC" in fetched_raw:
        bkx, spx = bank_series, fetched_raw["^GSPC"]
        kre = fetched_raw.get("KRE", {})
        common = sorted(set(bkx.keys()) & set(spx.keys()))
        if len(common) > 21:
            for i in range(20, len(common)):
                dt, prev_dt = common[i], common[i - 20]
                bkx_ret = (bkx[dt] / bkx[prev_dt] - 1.0) * 100.0
                spx_ret = (spx[dt] / spx[prev_dt] - 1.0) * 100.0
                rel = bkx_ret - spx_ret
                extra: dict[str, object] = {
                    "bkx_1m_pct": round(bkx_ret, 2),
                    "spx_1m_pct": round(spx_ret, 2),
                }
                if bank_proxy:
                    extra["bank_proxy"] = bank_proxy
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

    # Private credit BDC basket (fixed base date = 100)
    bdc_series = [fetched_raw[s] for s in ("BIZD", "ARCC", "OBDC") if s in fetched_raw]
    bdc_idx, bdc_base = _build_equal_weight_index(bdc_series, base_value=100.0)
    if bdc_idx:
        for i, (dt, val) in enumerate(bdc_idx):
            rec = {
                "indicator_code": "private_credit_bdc",
                "obs_date": dt,
                "value": val,
                "source_status": "live",
            }
            if bdc_base and i == len(bdc_idx) - 1:
                rec["extra"] = {"base_date": bdc_base}
            res.records.append(rec)
        res.live_indicators.append("private_credit_bdc")

    # US AI Infra equal-weight basket (NVDA / TSM / AVGO / VRT, fixed base date = 100)
    ai_series = [fetched_raw[s] for s in ("NVDA", "TSM", "AVGO", "VRT") if s in fetched_raw]
    ai_idx, ai_base = _build_equal_weight_index(ai_series, base_value=100.0)
    if ai_idx:
        for i, (dt, val) in enumerate(ai_idx):
            rec = {
                "indicator_code": "ai_infra_basket_us",
                "obs_date": dt,
                "value": val,
                "source_status": "live",
            }
            if ai_base and i == len(ai_idx) - 1:
                rec["extra"] = {"base_date": ai_base}
            res.records.append(rec)
        res.live_indicators.append("ai_infra_basket_us")

    return res
