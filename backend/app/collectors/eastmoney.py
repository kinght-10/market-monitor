from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Any

from .base import CollectorResult, HttpClient

EM_KLINE_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
    "&fields2=f51,f52,f53,f54,f55,f56,f57,f59"
    "&klt=101&fqt=1&end=20500101&lmt={limit}"
)

# Breadth counts (f104=up, f105=down, f106=flat) must use ulist.np; stock/get returns '-' for indices
EM_MARKET_BREADTH_URL = (
    "https://push2.eastmoney.com/api/qt/ulist.np/get"
    "?fltt=2&invt=2&secids=1.000001,0.399001"
    "&fields=f12,f14,f104,f105,f106&ut=fa5fd1943c7b386f172d6893dbfba10b"
)

# Eastmoney Datacenter v1 requires columns=ALL&source=WEB&client=WEB; omitting them returns result=null silently
EM_DC_V1_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?columns=ALL&source=WEB&client=WEB"
    "&pageSize={page_size}&pageNumber=1&sortColumns={sort_col}&sortTypes=-1"
    "&reportName={report}"
)

# Eastmoney China/US Treasury Yield endpoint (returns CN 10Y, US 10Y, US 2Y, US 10Y-2Y in one call)
EM_DC_V0_BOND_URL = (
    "https://datacenter.eastmoney.com/api/data/get"
    "?type=RPTA_WEB_TREASURYYIELD&sty=ALL&st=SOLAR_DATE&sr=-1"
    "&token=894050c76af8597a853f5b408b759f5d&p=1&ps=500"
)

# Eastmoney US macro economic value endpoint (fallback when FRED times out on cloud IPs)
EM_DC_USA_MACRO_URL = (
    "https://datacenter-web.eastmoney.com/api/data/v1/get"
    "?reportName=RPT_ECONOMICVALUE_USA&columns=ALL"
    "&filter=(INDICATOR_ID%3D%22{indicator_id}%22)"
    "&pageNumber=1&pageSize=120&sortColumns=REPORT_DATE&sortTypes=-1"
    "&source=WEB&client=WEB"
)

EM_DC_HEADERS = {"Referer": "https://data.eastmoney.com/"}

CSINDEX_PERF_URL = (
    "https://www.csindex.com.cn/csindex-home/perf/index-perf"
    "?indexCode={index_code}&startDate={start_date}&endDate={end_date}"
)

DEFAULT_BASKET_ANCHOR_DATE = "2025-06-02"

# 7 core National Team broad-based ETFs (CSI300 x4, SSE50, CSI500, CSI1000)
NATIONAL_TEAM_ETFS: list[tuple[str, str]] = [
    ("1.510300", "华泰柏瑞沪深300ETF"),
    ("1.510310", "易方达沪深300ETF"),
    ("1.510330", "华夏沪深300ETF"),
    ("0.159919", "嘉实沪深300ETF"),
    ("1.510050", "华夏上证50ETF"),
    ("1.510500", "南方中证500ETF"),
    ("1.512100", "南方中证1000ETF"),
]

CPO_BASKET_STOCKS: list[str] = ["0.300308", "0.300502", "0.300394"]
DOMESTIC_AI_STOCKS: list[str] = ["1.688041", "1.688256", "1.603019", "0.000977"]


def _normalize_date(raw: Any) -> str | None:
    s = str(raw or "").strip()
    if len(s) == 8 and s.isdigit():
        return f"{s[:4]}-{s[4:6]}-{s[6:8]}"
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        return s[:10]
    return None


def parse_csindex_pe_payload(payload: dict[str, Any]) -> list[tuple[str, float]]:
    """Parse CSIndex official index-perf JSON into sorted (YYYY-MM-DD, pe_ttm) pairs."""
    if not isinstance(payload, dict):
        return []
    code_val = payload.get("code")
    if code_val is not None and str(code_val) != "200":
        return []
    rows = payload.get("data") or []
    by_date: dict[str, float] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        dt = _normalize_date(row.get("tradeDate"))
        peg = row.get("peg")
        if not dt or peg in (None, "", "-"):
            continue
        try:
            val = float(peg)
            if 3.0 <= val <= 100.0:
                by_date[dt] = round(val, 2)
        except (TypeError, ValueError):
            continue
    return sorted(by_date.items())


def parse_market_breadth_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Parse Eastmoney ulist.np Shanghai+Shenzhen up/down/flat counts."""
    diff = ((payload.get("data") or {}).get("diff")) or []
    if isinstance(diff, dict):
        diff = list(diff.values())
    up_total = 0
    down_total = 0
    flat_total = 0
    valid_markets = 0
    for row in diff:
        if not isinstance(row, dict):
            continue
        try:
            u = int(row.get("f104"))
            d = int(row.get("f105"))
            f = int(row.get("f106") or 0)
        except (TypeError, ValueError):
            continue
        if u < 0 or d < 0 or f < 0 or (u + d + f) <= 0:
            continue
        up_total += u
        down_total += d
        flat_total += f
        valid_markets += 1
    total = up_total + down_total + flat_total
    if valid_markets == 0 or total <= 0:
        return None
    return {
        "up_ratio": round((up_total / total) * 100.0, 1),
        "up_count": up_total,
        "down_count": down_total,
        "flat_count": flat_total,
        "total_count": total,
    }


def _fetch_em_kline(client: HttpClient, secid: str, limit: int = 380) -> list[dict[str, Any]]:
    url = EM_KLINE_URL.format(secid=secid, limit=limit)
    payload: Any = None
    for attempt in range(2):
        try:
            payload = client.get_json(url)
            break
        except Exception:
            if attempt == 0:
                time.sleep(0.4)
                continue
            raise
    klines = ((payload.get("data") or {}).get("klines")) or []
    rows: list[dict[str, Any]] = []
    for line in klines:
        parts = line.split(",")
        if len(parts) < 8:
            continue
        try:
            rows.append(
                {
                    "date": parts[0],
                    "close": float(parts[2]),
                    "amount": float(parts[6]),  # RMB yuan
                    "pct_chg": float(parts[7]),
                }
            )
        except ValueError:
            continue
    return rows


def normalize_margin_trillion(raw_val: Any) -> float | None:
    """Normalize A-share margin balance from yuan (>1e9), yi-yuan (>1e3), or trillion-yuan to trillion RMB."""
    if raw_val in (None, "", "-"):
        return None
    try:
        v = float(raw_val)
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    if v > 1e9:
        v = v / 1e12
    elif v > 1e3:
        v = v / 1e4
    if not (0.2 <= v <= 20.0):
        return None
    return round(v, 3)


def parse_em_treasury_rows(rows: list[dict[str, Any]]) -> dict[str, list[tuple[str, float]]]:
    """Parse Eastmoney RPTA_WEB_TREASURYYIELD rows into CN10Y, US10Y, and US 10Y-2Y spread (bp)."""
    cn10: dict[str, float] = {}
    us10: dict[str, float] = {}
    us_spread: dict[str, float] = {}

    for r in rows:
        if not isinstance(r, dict):
            continue
        dt = _normalize_date(r.get("SOLAR_DATE"))
        if not dt:
            continue

        raw_cn10 = r.get("EMM00166466")
        if raw_cn10 not in (None, "", "-"):
            try:
                v = float(raw_cn10)
                if 0.0 < v < 20.0:
                    cn10[dt] = round(v, 3)
            except (TypeError, ValueError):
                pass

        val_us10: float | None = None
        raw_us10 = r.get("EMG00001310")
        if raw_us10 not in (None, "", "-"):
            try:
                v = float(raw_us10)
                if 0.0 < v < 20.0:
                    val_us10 = v
                    us10[dt] = round(v, 4)
            except (TypeError, ValueError):
                pass

        raw_spread = r.get("EMG01339436")
        if raw_spread not in (None, "", "-"):
            try:
                us_spread[dt] = round(float(raw_spread) * 100.0, 2)
            except (TypeError, ValueError):
                pass
        elif val_us10 is not None:
            raw_us2 = r.get("EMG00001306")
            if raw_us2 not in (None, "", "-"):
                try:
                    us_spread[dt] = round((val_us10 - float(raw_us2)) * 100.0, 2)
                except (TypeError, ValueError):
                    pass

    return {
        "cn_10y_yield": sorted(cn10.items()),
        "us_10y_yield": sorted(us10.items()),
        "us_10y_2y_spread": sorted(us_spread.items()),
    }


def compute_sahm_from_unrate(points: list[tuple[str, float]]) -> list[tuple[str, float]]:
    """Compute Claudia Sahm's real-time recession indicator from monthly US unemployment rate (%).

    Formula: 3-month moving average minus the minimum of 3-month moving averages over the prior 12 months
    (floored at 0.0 percentage points).
    """
    dedup = sorted({dt: val for dt, val in points}.items())
    if len(dedup) < 15:
        return []
    ma3: list[tuple[str, float]] = []
    for i in range(2, len(dedup)):
        avg = (dedup[i][1] + dedup[i - 1][1] + dedup[i - 2][1]) / 3.0
        ma3.append((dedup[i][0], avg))
    if len(ma3) < 13:
        return []
    out: list[tuple[str, float]] = []
    for i in range(12, len(ma3)):
        window_min = min(ma3[j][1] for j in range(i - 12, i + 1))
        out.append((ma3[i][0], round(max(0.0, ma3[i][1] - window_min), 2)))
    return out


def _fetch_dc(
    client: HttpClient,
    report: str,
    sort_col: str,
    page_size: int = 24,
) -> list[dict[str, Any]]:
    url = EM_DC_V1_URL.format(report=report, sort_col=sort_col, page_size=page_size)
    payload = client.get_json(url, headers=EM_DC_HEADERS)
    rows = ((payload.get("result") or {}).get("data")) or []
    if not rows:
        msg = payload.get("message") or payload.get("code") or "empty data"
        raise RuntimeError(f"Empty Eastmoney datacenter response for {report}: {msg}")
    return rows


def _fetch_em_treasury_rows(client: HttpClient) -> list[dict[str, Any]]:
    """Fetch Eastmoney China/US Treasury yield table using v0 primary endpoint with v1 fallback."""
    errors: list[str] = []
    try:
        payload = client.get_json(EM_DC_V0_BOND_URL, headers=EM_DC_HEADERS)
        rows = ((payload.get("result") or {}).get("data")) or []
        if rows:
            return rows
        errors.append("v0 empty")
    except Exception as exc:
        errors.append(f"v0: {exc}")

    try:
        return _fetch_dc(client, "RPTA_WEB_TREASURYYIELD", "SOLAR_DATE", page_size=300)
    except Exception as exc:
        errors.append(f"v1: {exc}")

    raise RuntimeError("; ".join(errors))


def _build_equal_weight_from_klines(
    kline_map: dict[str, list[dict[str, Any]]],
    base_value: float = 100.0,
    anchor_date: str = DEFAULT_BASKET_ANCHOR_DATE,
) -> tuple[list[tuple[str, float]], str | None]:
    """Build equal-weight index anchored to the first common date >= anchor_date to avoid rolling drift."""
    series = [{r["date"]: r["close"] for r in rows} for rows in kline_map.values() if len(rows) >= 20]
    if not series:
        return [], None
    common = sorted(set.intersection(*(set(s.keys()) for s in series)))
    if not common:
        return [], None
    base_date = next((dt for dt in common if dt >= anchor_date), common[0])
    bases = [s[base_date] for s in series]
    if any(b <= 0 for b in bases):
        return [], None
    out: list[tuple[str, float]] = []
    for dt in common:
        avg_rel = sum(s[dt] / b for s, b in zip(series, bases)) / len(series)
        out.append((dt, round(avg_rel * base_value, 2)))
    return out, base_date


def compute_national_team_series(
    etf_klines: dict[str, list[dict[str, Any]]],
    csi300_by_date: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Compute A-share National Team broad-based ETF composite surge signal.

    Signal value = (Daily sum of 7 core ETFs turnover / 20-day MA turnover)
                   * slight boost when CSI300 closes down or rebounds off intraday dip.
    """
    date_amounts: dict[str, dict[str, float]] = {}
    for label, rows in etf_klines.items():
        for r in rows:
            date_amounts.setdefault(r["date"], {})[label] = r["amount"] / 1e8  # 亿元

    valid_dates = sorted(
        dt for dt, amt_map in date_amounts.items() if len(amt_map) >= max(3, len(etf_klines) // 2)
    )
    if len(valid_dates) < 21:
        return []

    totals = [sum(date_amounts[dt].values()) for dt in valid_dates]
    records: list[dict[str, Any]] = []
    for idx in range(20, len(valid_dates)):
        dt = valid_dates[idx]
        today_total = totals[idx]
        ma20 = sum(totals[idx - 20 : idx]) / 20.0
        if ma20 <= 0:
            continue
        raw_ratio = today_total / ma20
        csi_chg = (csi300_by_date.get(dt) or {}).get("pct_chg", 0.0)
        # Down-day heavy buying gets a modest weighting to distinguish defensive intervention
        weighted_ratio = raw_ratio * (1.12 if csi_chg <= -0.6 and raw_ratio >= 1.25 else 1.0)
        if weighted_ratio >= 1.80:
            regime = "疑似强力护盘托底"
        elif weighted_ratio >= 1.35:
            regime = "温和托盘放量"
        else:
            regime = "常态潜伏"

        top_breakdown = {
            k: round(v, 2)
            for k, v in sorted(date_amounts[dt].items(), key=lambda kv: kv[1], reverse=True)[:5]
        }
        records.append(
            {
                "indicator_code": "ashare_national_team_signal",
                "obs_date": dt,
                "value": round(weighted_ratio, 2),
                "source_status": "live",
                "extra": {
                    "raw_vol_ratio": round(raw_ratio, 2),
                    "total_turnover_yi": round(today_total, 2),
                    "ma20_turnover_yi": round(ma20, 2),
                    "csi300_pct_chg": round(csi_chg, 2),
                    "regime": regime,
                    "top_etfs_yi": top_breakdown,
                },
            }
        )
    return records


def collect_eastmoney(client: HttpClient) -> CollectorResult:
    """Fetch A-share indices, turnover, breadth, CSI300 PE-TTM, National Team ETFs, and China AI compute baskets."""
    res = CollectorResult(source_group="eastmoney")

    index_map = {
        "sh_index": "1.000001",
        "csi300": "1.000300",
        "star50": "1.000688",
    }
    fetched_indices: dict[str, list[dict[str, Any]]] = {}

    for code, secid in index_map.items():
        try:
            rows = _fetch_em_kline(client, secid)
            fetched_indices[code] = rows
            if rows:
                for r in rows:
                    res.records.append(
                        {
                            "indicator_code": code,
                            "obs_date": r["date"],
                            "value": round(r["close"], 2),
                            "source_status": "live",
                        }
                    )
                res.live_indicators.append(code)
        except Exception as exc:
            res.errors[code] = str(exc)

    # CSI1000 & SZ Composite for style ratio and full Shanghai + Shenzhen turnover
    try:
        csi1000 = _fetch_em_kline(client, "1.000852")
        csi300_rows = fetched_indices.get("csi300", [])
        if csi1000 and csi300_rows:
            c300 = {r["date"]: r["close"] for r in csi300_rows}
            for r in csi1000:
                if r["date"] in c300 and c300[r["date"]] > 0:
                    res.records.append(
                        {
                            "indicator_code": "csi1000_csi300_ratio",
                            "obs_date": r["date"],
                            "value": round(r["close"] / c300[r["date"]], 4),
                            "source_status": "live",
                        }
                    )
            res.live_indicators.append("csi1000_csi300_ratio")
    except Exception as exc:
        res.errors["csi1000_csi300_ratio"] = str(exc)

    # Full Shanghai + Shenzhen turnover: SSE Composite (1.000001) + SZSE Composite (0.399106, fallback 0.399001)
    try:
        sz_secid = "0.399106"
        sz_rows = _fetch_em_kline(client, sz_secid)
        if not sz_rows:
            sz_secid = "0.399001"
            sz_rows = _fetch_em_kline(client, sz_secid)
        sh_rows = fetched_indices.get("sh_index", [])
        if sz_rows and sh_rows:
            sz_amt = {r["date"]: r["amount"] for r in sz_rows}
            for r in sh_rows:
                if r["date"] in sz_amt:
                    sh_t = r["amount"] / 1e12
                    sz_t = sz_amt[r["date"]] / 1e12
                    total_trillion = sh_t + sz_t
                    res.records.append(
                        {
                            "indicator_code": "ashare_turnover",
                            "obs_date": r["date"],
                            "value": round(total_trillion, 3),
                            "source_status": "live",
                            "extra": {
                                "sh_trillion": round(sh_t, 3),
                                "sz_trillion": round(sz_t, 3),
                                "sz_secid": sz_secid,
                            },
                        }
                    )
            res.live_indicators.append("ashare_turnover")
    except Exception as exc:
        res.errors["ashare_turnover"] = str(exc)

    # A-share market breadth (up / total ratio) via Eastmoney ulist.np
    try:
        breadth_payload = client.get_json(EM_MARKET_BREADTH_URL)
        breadth = parse_market_breadth_payload(breadth_payload)
        if breadth:
            sh_rows = fetched_indices.get("sh_index", [])
            obs_date = (
                sh_rows[-1]["date"]
                if sh_rows
                else datetime.now(timezone.utc).strftime("%Y-%m-%d")
            )
            res.records.append(
                {
                    "indicator_code": "ashare_up_ratio",
                    "obs_date": obs_date,
                    "value": breadth["up_ratio"],
                    "source_status": "live",
                    "extra": {
                        "up_count": breadth["up_count"],
                        "down_count": breadth["down_count"],
                        "flat_count": breadth["flat_count"],
                        "total_count": breadth["total_count"],
                    },
                }
            )
            res.live_indicators.append("ashare_up_ratio")
    except Exception as exc:
        res.errors["ashare_up_ratio"] = str(exc)

    # CSI 300 PE-TTM full history via CSIndex official index-perf endpoint
    try:
        end_dt = datetime.now(timezone.utc)
        start_dt = end_dt - timedelta(days=560)
        pe_url = CSINDEX_PERF_URL.format(
            index_code="000300",
            start_date=start_dt.strftime("%Y%m%d"),
            end_date=end_dt.strftime("%Y%m%d"),
        )
        pe_payload = client.get_json(
            pe_url,
            headers={"Referer": "https://www.csindex.com.cn/"},
        )
        pe_points = parse_csindex_pe_payload(pe_payload)
        if pe_points:
            for dt, val in pe_points:
                res.records.append(
                    {
                        "indicator_code": "csi300_pe_ttm",
                        "obs_date": dt,
                        "value": val,
                        "source_status": "live",
                    }
                )
            res.live_indicators.append("csi300_pe_ttm")
    except Exception as exc:
        res.errors["csi300_pe_ttm"] = str(exc)

    # National Team 7 broad-based ETFs composite signal
    etf_klines: dict[str, list[dict[str, Any]]] = {}
    for secid, name in NATIONAL_TEAM_ETFS:
        try:
            etf_klines[name] = _fetch_em_kline(client, secid, limit=260)
        except Exception as exc:
            res.errors[f"etf:{secid}"] = str(exc)

    if etf_klines:
        csi300_by_date = {r["date"]: r for r in fetched_indices.get("csi300", [])}
        nt_records = compute_national_team_series(etf_klines, csi300_by_date)
        if nt_records:
            res.records.extend(nt_records)
            res.live_indicators.append("ashare_national_team_signal")

    # A-share CPO / Optical Module basket (fixed base date = 100)
    cpo_klines: dict[str, list[dict[str, Any]]] = {}
    for secid in CPO_BASKET_STOCKS:
        try:
            cpo_klines[secid] = _fetch_em_kline(client, secid, limit=480)
        except Exception as exc:
            res.errors[f"cpo:{secid}"] = str(exc)
    cpo_idx, cpo_base = _build_equal_weight_from_klines(cpo_klines)
    if cpo_idx:
        for i, (dt, val) in enumerate(cpo_idx):
            rec: dict[str, Any] = {
                "indicator_code": "ai_cpo_basket_cn",
                "obs_date": dt,
                "value": val,
                "source_status": "live",
            }
            if cpo_base and i == len(cpo_idx) - 1:
                rec["extra"] = {"base_date": cpo_base}
            res.records.append(rec)
        res.live_indicators.append("ai_cpo_basket_cn")

    # A-share Domestic Compute basket (fixed base date = 100)
    dom_klines: dict[str, list[dict[str, Any]]] = {}
    for secid in DOMESTIC_AI_STOCKS:
        try:
            dom_klines[secid] = _fetch_em_kline(client, secid, limit=480)
        except Exception as exc:
            res.errors[f"dom_ai:{secid}"] = str(exc)
    dom_idx, dom_base = _build_equal_weight_from_klines(dom_klines)
    if dom_idx:
        for i, (dt, val) in enumerate(dom_idx):
            rec = {
                "indicator_code": "ai_domestic_compute_cn",
                "obs_date": dt,
                "value": val,
                "source_status": "live",
            }
            if dom_base and i == len(dom_idx) - 1:
                rec["extra"] = {"base_date": dom_base}
            res.records.append(rec)
        res.live_indicators.append("ai_domestic_compute_cn")

    # Eastmoney Datacenter public JSON for China macro, CN 10Y bond yield, and A-share margin balance
    # China PMI
    try:
        rows = _fetch_dc(client, "RPT_ECONOMY_PMI", "REPORT_DATE", page_size=36)
        pts = []
        for r in rows:
            dt = _normalize_date(r.get("REPORT_DATE"))
            val = r.get("MAKE_INDEX")
            if dt and val not in (None, "", "-"):
                pts.append((dt, float(val)))
        if not pts:
            raise RuntimeError("No valid MAKE_INDEX points in RPT_ECONOMY_PMI")
        for dt, val in pts:
            res.records.append(
                {"indicator_code": "cn_pmi_mfg", "obs_date": dt, "value": round(val, 1), "source_status": "live"}
            )
        res.live_indicators.append("cn_pmi_mfg")
    except Exception as exc:
        res.errors["cn_pmi_mfg"] = str(exc)

    # China CPI YoY
    try:
        rows = _fetch_dc(client, "RPT_ECONOMY_CPI", "REPORT_DATE", page_size=36)
        pts = []
        for r in rows:
            dt = _normalize_date(r.get("REPORT_DATE"))
            val = r.get("NATIONAL_SAME")
            if dt and val not in (None, "", "-"):
                pts.append((dt, float(val)))
        if not pts:
            raise RuntimeError("No valid NATIONAL_SAME points in RPT_ECONOMY_CPI")
        for dt, val in pts:
            res.records.append(
                {"indicator_code": "cn_cpi_yoy", "obs_date": dt, "value": round(val, 2), "source_status": "live"}
            )
        res.live_indicators.append("cn_cpi_yoy")
    except Exception as exc:
        res.errors["cn_cpi_yoy"] = str(exc)

    # China PPI YoY
    try:
        rows = _fetch_dc(client, "RPT_ECONOMY_PPI", "REPORT_DATE", page_size=36)
        pts = []
        for r in rows:
            dt = _normalize_date(r.get("REPORT_DATE"))
            val = r.get("BASE_SAME")
            if dt and val not in (None, "", "-"):
                pts.append((dt, float(val)))
        if not pts:
            raise RuntimeError("No valid BASE_SAME points in RPT_ECONOMY_PPI")
        for dt, val in pts:
            res.records.append(
                {"indicator_code": "cn_ppi_yoy", "obs_date": dt, "value": round(val, 2), "source_status": "live"}
            )
        res.live_indicators.append("cn_ppi_yoy")
    except Exception as exc:
        res.errors["cn_ppi_yoy"] = str(exc)

    # China M2 - M1 YoY scissors
    try:
        rows = _fetch_dc(client, "RPT_ECONOMY_CURRENCY_SUPPLY", "REPORT_DATE", page_size=36)
        pts = []
        for r in rows:
            dt = _normalize_date(r.get("REPORT_DATE"))
            m2 = r.get("BASIC_CURRENCY_SAME")
            m1 = r.get("CURRENCY_SAME")
            if dt and m2 not in (None, "", "-") and m1 not in (None, "", "-"):
                pts.append((dt, float(m2) - float(m1)))
        if not pts:
            raise RuntimeError("No valid M2/M1 points in RPT_ECONOMY_CURRENCY_SUPPLY")
        for dt, val in pts:
            res.records.append(
                {"indicator_code": "cn_m2_m1_scissors", "obs_date": dt, "value": round(val, 2), "source_status": "live"}
            )
        res.live_indicators.append("cn_m2_m1_scissors")
    except Exception as exc:
        res.errors["cn_m2_m1_scissors"] = str(exc)

    # China 10Y Treasury Yield (ChinaBond via Eastmoney v0 primary + v1 fallback)
    try:
        rows = _fetch_em_treasury_rows(client)
        parsed_bonds = parse_em_treasury_rows(rows)
        pts = parsed_bonds["cn_10y_yield"]
        if not pts:
            raise RuntimeError("No valid EMM00166466 points in RPTA_WEB_TREASURYYIELD")
        for dt, val in pts:
            res.records.append(
                {"indicator_code": "cn_10y_yield", "obs_date": dt, "value": val, "source_status": "live"}
            )
        res.live_indicators.append("cn_10y_yield")
    except Exception as exc:
        res.errors["cn_10y_yield"] = str(exc)

    # A-share Margin Balance (万亿元): RPTA_WEB_MARGIN_DAILYTRADE primary + RPTA_RZRQ_LSHJ fallback
    try:
        margin_pts: dict[str, float] = {}
        margin_errors: list[str] = []
        try:
            rows = _fetch_dc(client, "RPTA_WEB_MARGIN_DAILYTRADE", "STATISTICS_DATE", page_size=260)
            for r in rows:
                dt = _normalize_date(r.get("STATISTICS_DATE"))
                if not dt:
                    continue
                fin = r.get("FIN_BALANCE")
                loan = r.get("LOAN_BALANCE")
                raw = fin
                if fin not in (None, "", "-") and loan not in (None, "", "-"):
                    try:
                        raw = float(fin) + float(loan)
                    except (TypeError, ValueError):
                        raw = fin
                val = normalize_margin_trillion(raw)
                if val is not None:
                    margin_pts[dt] = val
        except Exception as exc:
            margin_errors.append(f"dailytrade: {exc}")

        if not margin_pts:
            try:
                rows = _fetch_dc(client, "RPTA_RZRQ_LSHJ", "DIM_DATE", page_size=260)
                for r in rows:
                    dt = _normalize_date(r.get("DIM_DATE"))
                    if not dt:
                        continue
                    raw = r.get("RZRQYE") if r.get("RZRQYE") not in (None, "", "-") else r.get("RZYE")
                    val = normalize_margin_trillion(raw)
                    if val is not None:
                        margin_pts[dt] = val
            except Exception as exc:
                margin_errors.append(f"lshj: {exc}")

        if not margin_pts:
            raise RuntimeError("; ".join(margin_errors) or "No valid margin balance rows")
        for dt, val in sorted(margin_pts.items()):
            res.records.append(
                {"indicator_code": "margin_balance", "obs_date": dt, "value": val, "source_status": "live"}
            )
        res.live_indicators.append("margin_balance")
    except Exception as exc:
        res.errors["margin_balance"] = str(exc)

    return res


def collect_eastmoney_us_bonds_fallback(
    client: HttpClient,
    missing_codes: set[str] | None = None,
) -> CollectorResult:
    """Fallback US 10Y Yield and US 10Y-2Y Spread from Eastmoney RPTA_WEB_TREASURYYIELD when FRED fails."""
    res = CollectorResult(source_group="eastmoney_us_bonds_fallback")
    wanted = missing_codes if missing_codes is not None else {"us_10y_yield", "us_10y_2y_spread"}
    targets = wanted & {"us_10y_yield", "us_10y_2y_spread"}
    if not targets:
        return res

    try:
        rows = _fetch_em_treasury_rows(client)
        parsed = parse_em_treasury_rows(rows)
        for code in ("us_10y_yield", "us_10y_2y_spread"):
            if code not in targets:
                continue
            pts = parsed.get(code) or []
            if pts:
                for dt, val in pts:
                    res.records.append(
                        {
                            "indicator_code": code,
                            "obs_date": dt,
                            "value": val,
                            "source_status": "live",
                            "extra": {"fallback_source": "Eastmoney RPTA_WEB_TREASURYYIELD"},
                        }
                    )
                res.live_indicators.append(code)
            else:
                res.errors[code] = f"No valid {code} points in RPTA_WEB_TREASURYYIELD"
    except Exception as exc:
        for code in sorted(targets):
            res.errors[code] = str(exc)
    return res


def _fetch_em_usa_macro_series(client: HttpClient, indicator_id: str) -> list[tuple[str, float]]:
    url = EM_DC_USA_MACRO_URL.format(indicator_id=indicator_id)
    payload = client.get_json(url, headers=EM_DC_HEADERS)
    rows = ((payload.get("result") or {}).get("data")) or []
    by_date: dict[str, float] = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        dt = _normalize_date(r.get("REPORT_DATE"))
        val = r.get("VALUE")
        if dt and val not in (None, "", "-"):
            try:
                by_date[dt] = float(val)
            except (TypeError, ValueError):
                continue
    return sorted(by_date.items())


def collect_eastmoney_us_macro_fallback(
    client: HttpClient,
    missing_codes: set[str] | None = None,
    lookback_days: int = 560,
) -> CollectorResult:
    """Fallback US CPI YoY, Unemployment Rate, and derived Sahm Rule from Eastmoney when FRED times out."""
    res = CollectorResult(source_group="eastmoney_us_macro_fallback")
    wanted = (
        missing_codes
        if missing_codes is not None
        else {"us_cpi_yoy", "us_unrate", "us_sahm_rule"}
    )
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")

    if "us_cpi_yoy" in wanted:
        try:
            pts = _fetch_em_usa_macro_series(client, "EMG00000733")
            filtered = [(dt, round(v, 2)) for dt, v in pts if dt >= cutoff]
            if filtered:
                for dt, val in filtered:
                    res.records.append(
                        {
                            "indicator_code": "us_cpi_yoy",
                            "obs_date": dt,
                            "value": val,
                            "source_status": "live",
                            "extra": {"fallback_source": "Eastmoney EMG00000733"},
                        }
                    )
                res.live_indicators.append("us_cpi_yoy")
            else:
                res.errors["us_cpi_yoy"] = "Empty Eastmoney EMG00000733 response"
        except Exception as exc:
            res.errors["us_cpi_yoy"] = str(exc)

    if "us_unrate" in wanted or "us_sahm_rule" in wanted:
        try:
            unrate_all = _fetch_em_usa_macro_series(client, "EMG00001039")
            if not unrate_all:
                raise RuntimeError("Empty Eastmoney EMG00001039 response")

            if "us_unrate" in wanted:
                filtered_u = [(dt, round(v, 2)) for dt, v in unrate_all if dt >= cutoff]
                if filtered_u:
                    for dt, val in filtered_u:
                        res.records.append(
                            {
                                "indicator_code": "us_unrate",
                                "obs_date": dt,
                                "value": val,
                                "source_status": "live",
                                "extra": {"fallback_source": "Eastmoney EMG00001039"},
                            }
                        )
                    res.live_indicators.append("us_unrate")

            if "us_sahm_rule" in wanted:
                sahm_all = compute_sahm_from_unrate(unrate_all)
                filtered_s = [(dt, v) for dt, v in sahm_all if dt >= cutoff]
                if filtered_s:
                    for dt, val in filtered_s:
                        res.records.append(
                            {
                                "indicator_code": "us_sahm_rule",
                                "obs_date": dt,
                                "value": val,
                                "source_status": "live",
                                "extra": {"fallback_source": "Derived from Eastmoney US UNRATE"},
                            }
                        )
                    res.live_indicators.append("us_sahm_rule")
                else:
                    res.errors["us_sahm_rule"] = "Insufficient UNRATE history for Sahm Rule"
        except Exception as exc:
            if "us_unrate" in wanted:
                res.errors["us_unrate"] = str(exc)
            if "us_sahm_rule" in wanted:
                res.errors["us_sahm_rule"] = str(exc)

    return res

