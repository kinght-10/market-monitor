from __future__ import annotations

from typing import Any

from .base import CollectorResult, HttpClient

EM_KLINE_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid={secid}&fields1=f1,f2,f3,f4,f5,f6"
    "&fields2=f51,f52,f53,f54,f55,f56,f57,f59"
    "&klt=101&fqt=1&end=20500101&lmt={limit}"
)

EM_BREADTH_URL = (
    "https://push2.eastmoney.com/api/qt/clist/get"
    "?pn=1&pz=1&po=1&np=1&fltt=2&invt=2&fid=f3&fs=m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23&fields=f12,f3"
)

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


def _fetch_em_kline(client: HttpClient, secid: str, limit: int = 380) -> list[dict[str, Any]]:
    payload = client.get_json(EM_KLINE_URL.format(secid=secid, limit=limit))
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


def _build_equal_weight_from_klines(
    kline_map: dict[str, list[dict[str, Any]]], base_value: float = 100.0
) -> list[tuple[str, float]]:
    series = [{r["date"]: r["close"] for r in rows} for rows in kline_map.values() if len(rows) >= 20]
    if not series:
        return []
    common = sorted(set.intersection(*(set(s.keys()) for s in series)))
    if not common:
        return []
    base_date = common[0]
    bases = [s[base_date] for s in series]
    if any(b <= 0 for b in bases):
        return []
    out: list[tuple[str, float]] = []
    for dt in common:
        avg_rel = sum(s[dt] / b for s, b in zip(series, bases)) / len(series)
        out.append((dt, round(avg_rel * base_value, 2)))
    return out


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
    """Fetch A-share indices, turnover, National Team ETFs, and China AI compute baskets."""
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

    # CSI1000 & SZ Composite for style ratio and total market turnover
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

    try:
        sz_rows = _fetch_em_kline(client, "0.399001")
        sh_rows = fetched_indices.get("sh_index", [])
        if sz_rows and sh_rows:
            sz_amt = {r["date"]: r["amount"] for r in sz_rows}
            for r in sh_rows:
                if r["date"] in sz_amt:
                    total_trillion = (r["amount"] + sz_amt[r["date"]]) / 1e12
                    res.records.append(
                        {
                            "indicator_code": "ashare_turnover",
                            "obs_date": r["date"],
                            "value": round(total_trillion, 3),
                            "source_status": "live",
                        }
                    )
            res.live_indicators.append("ashare_turnover")
    except Exception as exc:
        res.errors["ashare_turnover"] = str(exc)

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

    # A-share CPO / Optical Module basket
    cpo_klines: dict[str, list[dict[str, Any]]] = {}
    for secid in CPO_BASKET_STOCKS:
        try:
            cpo_klines[secid] = _fetch_em_kline(client, secid, limit=300)
        except Exception as exc:
            res.errors[f"cpo:{secid}"] = str(exc)
    cpo_idx = _build_equal_weight_from_klines(cpo_klines)
    if cpo_idx:
        for dt, val in cpo_idx:
            res.records.append(
                {
                    "indicator_code": "ai_cpo_basket_cn",
                    "obs_date": dt,
                    "value": val,
                    "source_status": "live",
                }
            )
        res.live_indicators.append("ai_cpo_basket_cn")

    # A-share Domestic Compute basket
    dom_klines: dict[str, list[dict[str, Any]]] = {}
    for secid in DOMESTIC_AI_STOCKS:
        try:
            dom_klines[secid] = _fetch_em_kline(client, secid, limit=300)
        except Exception as exc:
            res.errors[f"dom_ai:{secid}"] = str(exc)
    dom_idx = _build_equal_weight_from_klines(dom_klines)
    if dom_idx:
        for dt, val in dom_idx:
            res.records.append(
                {
                    "indicator_code": "ai_domestic_compute_cn",
                    "obs_date": dt,
                    "value": val,
                    "source_status": "live",
                }
            )
        res.live_indicators.append("ai_domestic_compute_cn")

    # Eastmoney Datacenter public JSON for China macro, CN 10Y bond yield, and A-share margin balance
    dc_base = (
        "https://datacenter-web.eastmoney.com/api/data/v1/get"
        "?pageSize=24&pageNumber=1&sortColumns={sort_col}&sortTypes=-1&reportName={report}"
    )

    def _fetch_dc(report: str, sort_col: str) -> list[dict[str, Any]]:
        payload = client.get_json(dc_base.format(report=report, sort_col=sort_col))
        return ((payload.get("result") or {}).get("data")) or []

    # China PMI
    try:
        rows = _fetch_dc("RPT_ECONOMY_PMI", "REPORT_DATE")
        pts = []
        for r in rows:
            dt = str(r.get("REPORT_DATE", ""))[:10]
            val = r.get("MAKE_INDEX")
            if dt and val is not None:
                pts.append((dt, float(val)))
        if pts:
            for dt, val in pts:
                res.records.append({"indicator_code": "cn_pmi_mfg", "obs_date": dt, "value": round(val, 1), "source_status": "live"})
            res.live_indicators.append("cn_pmi_mfg")
    except Exception as exc:
        res.errors["cn_pmi_mfg"] = str(exc)

    # China CPI YoY
    try:
        rows = _fetch_dc("RPT_ECONOMY_CPI", "REPORT_DATE")
        pts = []
        for r in rows:
            dt = str(r.get("REPORT_DATE", ""))[:10]
            val = r.get("NATIONAL_SAME")
            if dt and val is not None:
                pts.append((dt, float(val)))
        if pts:
            for dt, val in pts:
                res.records.append({"indicator_code": "cn_cpi_yoy", "obs_date": dt, "value": round(val, 2), "source_status": "live"})
            res.live_indicators.append("cn_cpi_yoy")
    except Exception as exc:
        res.errors["cn_cpi_yoy"] = str(exc)

    # China PPI YoY
    try:
        rows = _fetch_dc("RPT_ECONOMY_PPI", "REPORT_DATE")
        pts = []
        for r in rows:
            dt = str(r.get("REPORT_DATE", ""))[:10]
            val = r.get("BASE_SAME")
            if dt and val is not None:
                pts.append((dt, float(val)))
        if pts:
            for dt, val in pts:
                res.records.append({"indicator_code": "cn_ppi_yoy", "obs_date": dt, "value": round(val, 2), "source_status": "live"})
            res.live_indicators.append("cn_ppi_yoy")
    except Exception as exc:
        res.errors["cn_ppi_yoy"] = str(exc)

    # China M2 - M1 YoY scissors
    try:
        rows = _fetch_dc("RPT_ECONOMY_CURRENCY_SUPPLY", "REPORT_DATE")
        pts = []
        for r in rows:
            dt = str(r.get("REPORT_DATE", ""))[:10]
            m2 = r.get("BASIC_CURRENCY_SAME")
            m1 = r.get("CURRENCY_SAME")
            if dt and m2 is not None and m1 is not None:
                pts.append((dt, float(m2) - float(m1)))
        if pts:
            for dt, val in pts:
                res.records.append({"indicator_code": "cn_m2_m1_scissors", "obs_date": dt, "value": round(val, 2), "source_status": "live"})
            res.live_indicators.append("cn_m2_m1_scissors")
    except Exception as exc:
        res.errors["cn_m2_m1_scissors"] = str(exc)

    # China 10Y Treasury Yield (ChinaBond)
    try:
        url = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get"
            "?pageSize=260&pageNumber=1&sortColumns=SOLAR_DATE&sortTypes=-1"
            "&reportName=RPTA_WEB_TREASURYYIELD"
        )
        rows = ((client.get_json(url).get("result") or {}).get("data")) or []
        pts = []
        for r in rows:
            dt = str(r.get("SOLAR_DATE", ""))[:10]
            val = r.get("EMM00166466")  # China 10Y treasury yield
            if dt and val is not None:
                pts.append((dt, float(val)))
        if pts:
            for dt, val in pts:
                res.records.append({"indicator_code": "cn_10y_yield", "obs_date": dt, "value": round(val, 3), "source_status": "live"})
            res.live_indicators.append("cn_10y_yield")
    except Exception as exc:
        res.errors["cn_10y_yield"] = str(exc)

    # A-share Margin Balance (万亿元)
    try:
        url = (
            "https://datacenter-web.eastmoney.com/api/data/v1/get"
            "?pageSize=220&pageNumber=1&sortColumns=DIM_DATE&sortTypes=-1"
            "&reportName=RPTA_RZRQ_LSHJ"
        )
        rows = ((client.get_json(url).get("result") or {}).get("data")) or []
        pts = []
        for r in rows:
            dt = str(r.get("DIM_DATE", ""))[:10]
            val = r.get("RZYE")
            if dt and val is not None:
                pts.append((dt, float(val) / 1e12))
        if pts:
            for dt, val in pts:
                res.records.append({"indicator_code": "margin_balance", "obs_date": dt, "value": round(val, 3), "source_status": "live"})
            res.live_indicators.append("margin_balance")
    except Exception as exc:
        res.errors["margin_balance"] = str(exc)

    return res
