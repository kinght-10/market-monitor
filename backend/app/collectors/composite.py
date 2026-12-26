from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..db import Database
from ..metrics_catalog import CATEGORY_META, INDICATOR_MAP, INDICATORS, IndicatorSpec


def _find_value_days_ago(series: list[dict[str, Any]], days: int) -> float | None:
    if len(series) < 2:
        return None
    latest_dt = datetime.strptime(series[-1]["date"], "%Y-%m-%d")
    target = (latest_dt - timedelta(days=days)).strftime("%Y-%m-%d")
    candidate: float | None = None
    for pt in series:
        if pt["date"] <= target:
            candidate = pt["value"]
        else:
            break
    return candidate


def _percentile(values: list[float], current: float) -> float:
    if not values:
        return 50.0
    less_or_eq = sum(1 for v in values if v <= current)
    return round((less_or_eq / len(values)) * 100.0, 1)


def _format_quarter_label(obs_date: str | None) -> str:
    if not obs_date or len(obs_date) < 7:
        return "最新季度"
    try:
        year = int(obs_date[:4])
        month = int(obs_date[5:7])
        quarter = (month - 1) // 3 + 1
        return f"{year}Q{quarter}"
    except ValueError:
        return "最新季度"


def _next_year_label(obs_date: str | None) -> str:
    if not obs_date or len(obs_date) < 4:
        return "下一年度"
    try:
        return f"{int(obs_date[:4]) + 1} 年"
    except ValueError:
        return "下一年度"


def _combine_source_status(src_a: str, src_b: str) -> str:
    if src_a == "live" and src_b == "live":
        return "live"
    if src_a in {"live", "structured"} and src_b in {"live", "structured"}:
        return "structured"
    return "seed"


def _align_series_pair(
    series_a: list[dict[str, Any]],
    series_b: list[dict[str, Any]],
    max_lag_days: int = 5,
) -> list[tuple[str, float, str, float, str]]:
    """Align two time series by date, allowing up to max_lag_days carry-forward for holiday/T-1 lags."""
    if not series_a or not series_b:
        return []
    map_a = {p["date"]: (p["value"], p["source_status"], datetime.strptime(p["date"], "%Y-%m-%d")) for p in series_a}
    map_b = {p["date"]: (p["value"], p["source_status"], datetime.strptime(p["date"], "%Y-%m-%d")) for p in series_b}
    all_dates = sorted(set(map_a.keys()) | set(map_b.keys()))

    last_a: tuple[float, str, datetime] | None = None
    last_b: tuple[float, str, datetime] | None = None
    aligned: list[tuple[str, float, str, float, str]] = []

    for dt in all_dates:
        cur_dt = datetime.strptime(dt, "%Y-%m-%d")
        if dt in map_a:
            last_a = map_a[dt]
        if dt in map_b:
            last_b = map_b[dt]
        if last_a is None or last_b is None:
            continue
        lag_a = (cur_dt - last_a[2]).days
        lag_b = (cur_dt - last_b[2]).days
        if 0 <= lag_a <= max_lag_days and 0 <= lag_b <= max_lag_days:
            aligned.append((dt, last_a[0], last_a[1], last_b[0], last_b[1]))
    return aligned


def recompute_cross_source_derived(db: Database) -> list[dict[str, Any]]:
    """Recompute derived indicators that combine data from different upstream sources."""
    series_map = db.get_all_series_map()
    derived_records: list[dict[str, Any]] = []

    # 1. CN-US 10Y spread (bp)
    cn10_series = series_map.get("cn_10y_yield", [])
    us10_series = series_map.get("us_10y_yield", [])
    for dt, c_val, c_src, u_val, u_src in _align_series_pair(cn10_series, us10_series):
        derived_records.append(
            {
                "indicator_code": "cn_us_10y_spread",
                "obs_date": dt,
                "value": round((c_val - u_val) * 100.0, 0),
                "source_status": _combine_source_status(c_src, u_src),
            }
        )

    # 2. A-share ERP = 100 / CSI300_PE - CN10Y (%)
    pe_series = series_map.get("csi300_pe_ttm", [])
    for dt, p_val, p_src, c_val, c_src in _align_series_pair(pe_series, cn10_series):
        if p_val > 0:
            derived_records.append(
                {
                    "indicator_code": "ashare_erp",
                    "obs_date": dt,
                    "value": round((100.0 / p_val) - c_val, 2),
                    "source_status": _combine_source_status(p_src, c_src),
                }
            )

    if derived_records:
        db.upsert_observations(derived_records)
    return derived_records


def evaluate_indicator_status(
    spec: IndicatorSpec,
    latest_val: float,
    delta_1m: float | None,
    delta_3m_pct: float | None,
) -> tuple[str, str]:
    """Return (status_level, reason) where status_level in {'normal', 'warning', 'critical'}."""
    th = spec.thresholds or {}

    if "crit_above" in th and latest_val >= th["crit_above"]:
        return "critical", f"当前值 {latest_val:.{spec.decimals}f}{spec.unit} 已突破危险上限 {th['crit_above']}"
    if "crit_below" in th and latest_val <= th["crit_below"]:
        return "critical", f"当前值 {latest_val:.{spec.decimals}f}{spec.unit} 已跌破危险下限 {th['crit_below']}"

    # Special dynamic crisis rules from 经济危机跟踪指标.md
    if spec.code == "us_hy_oas" and delta_1m is not None and delta_1m >= 100.0:
        return "warning", f"近1个月高收益债利差急速扩大 +{delta_1m:.0f}bp（>100bp 警惕线）"
    if spec.code == "gpu_h100_hourly" and delta_3m_pct is not None and delta_3m_pct <= -15.0:
        return "warning", f"近3个月 H100 租赁均价下跌 {delta_3m_pct:.1f}%（超 -15% 警惕线）"

    if "warn_above" in th and latest_val >= th["warn_above"]:
        return "warning", f"当前值 {latest_val:.{spec.decimals}f}{spec.unit} 高于关注阈值 {th['warn_above']}"
    if "warn_below" in th and latest_val <= th["warn_below"]:
        return "warning", f"当前值 {latest_val:.{spec.decimals}f}{spec.unit} 低于关注阈值 {th['warn_below']}"

    return "normal", "处于常规运行区间"


def build_indicator_snapshots(db: Database) -> dict[str, dict[str, Any]]:
    """Build enriched snapshot cards for all 44 registered indicators."""
    series_map = db.get_all_series_map()
    snapshots: dict[str, dict[str, Any]] = {}

    for spec in INDICATORS:
        series = series_map.get(spec.code, [])
        if not series:
            snapshots[spec.code] = {
                **spec.to_dict(),
                "latest_value": None,
                "latest_date": None,
                "source_status": "missing",
                "delta": None,
                "delta_pct": None,
                "delta_1m": None,
                "delta_3m_pct": None,
                "percentile": None,
                "status": "normal",
                "status_reason": "暂无数据",
                "extra": {},
                "sparkline": [],
            }
            continue

        latest = series[-1]
        prev = series[-2] if len(series) >= 2 else None
        val = latest["value"]
        delta = round(val - prev["value"], 4) if prev else 0.0
        delta_pct = (
            round(((val - prev["value"]) / abs(prev["value"])) * 100.0, 2)
            if (prev and abs(prev["value"]) > 1e-9)
            else 0.0
        )

        val_1m = _find_value_days_ago(series, 30)
        delta_1m = round(val - val_1m, 4) if val_1m is not None else None
        val_3m = _find_value_days_ago(series, 90)
        delta_3m_pct = (
            round(((val - val_3m) / abs(val_3m)) * 100.0, 2)
            if (val_3m is not None and abs(val_3m) > 1e-9)
            else None
        )

        all_vals = [p["value"] for p in series]
        pct = _percentile(all_vals, val)
        status, reason = evaluate_indicator_status(spec, val, delta_1m, delta_3m_pct)

        # Custom semantic badge for National Team ETF signal
        if spec.code == "ashare_national_team_signal":
            if val >= 1.80:
                reason = f"放量 {val:.2f}x（≥1.80x），疑似国家队强力托底护盘"
            elif val >= 1.35:
                reason = f"放量 {val:.2f}x（1.35–1.80x），宽基 ETF 温和托盘放量"
            else:
                reason = f"放量 {val:.2f}x（<1.35x），宽基 ETF 处于常态潜伏"

        spark = [{"date": p["date"], "value": p["value"]} for p in series[-24:]]
        snapshots[spec.code] = {
            **spec.to_dict(),
            "latest_value": round(val, spec.decimals),
            "latest_date": latest["date"],
            "source_status": latest["source_status"],
            "fetched_at": latest["fetched_at"],
            "delta": round(delta, spec.decimals if spec.decimals <= 3 else 3),
            "delta_pct": delta_pct,
            "delta_1m": round(delta_1m, spec.decimals) if delta_1m is not None else None,
            "delta_3m_pct": delta_3m_pct,
            "percentile": pct,
            "status": status,
            "status_reason": reason,
            "extra": latest.get("extra") or {},
            "sparkline": spark,
        }

    return snapshots


def generate_alerts(snapshots: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    for code, snap in snapshots.items():
        if snap["latest_value"] is None:
            continue
        status = snap["status"]
        if status in {"warning", "critical"}:
            if code == "ashare_national_team_signal":
                title = (
                    "A股国家队宽基ETF强力护盘放量"
                    if status == "critical"
                    else "A股国家队宽基ETF温和托盘放量"
                )
                sev = "info" if status == "warning" else "warning"
            else:
                prefix = "高危红灯" if status == "critical" else "警惕关注"
                title = f"{prefix}：{snap['name']}"
                sev = status
            alerts.append(
                {
                    "indicator_code": code,
                    "severity": sev,
                    "title": title,
                    "message": snap["status_reason"],
                    "triggered_value": snap["latest_value"],
                    "obs_date": snap["latest_date"],
                }
            )
    return alerts


def build_crisis_monitor(snapshots: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Build the structured 'AI Hardware Selloff -> Global Economic Crisis' monitor."""

    def _val(code: str, default: float = 0.0) -> float:
        s = snapshots.get(code) or {}
        return float(s["latest_value"]) if s.get("latest_value") is not None else default

    def _snap(code: str) -> dict[str, Any]:
        return snapshots.get(code) or {}

    cw = _val("neocloud_cds_spread", 0.0)
    hy = _val("us_hy_oas", 0.0)
    hy_1m = _snap("us_hy_oas").get("delta_1m") or 0.0
    h100 = _val("gpu_h100_hourly", 3.5)
    h100_3m_pct = _snap("gpu_h100_hourly").get("delta_3m_pct") or 0.0
    kbw = _val("kbw_spx_rel_1m", 0.0)
    claims = _val("us_initial_claims", 200.0)
    sahm = _val("us_sahm_rule", 0.2)
    capex = _val("hyperscaler_capex", 200.0)
    krtw = _val("kr_tw_chip_export_yoy", 30.0)
    bdc = _val("private_credit_bdc", 95.0)

    # 4 escalation conditions from 经济危机跟踪指标.md
    conditions = [
        {
            "id": "cond_neocloud_credit",
            "title": "条件 1：新兴云信用单点引爆 (CoreWeave CDS > 1000bp)",
            "triggered": cw >= 1000.0,
            "current_text": f"{cw:.0f} bp",
            "threshold_text": "≥ 1000 bp 或实际违约/重组",
            "indicator_code": "neocloud_cds_spread",
        },
        {
            "id": "cond_hy_oas",
            "title": "条件 2：美国高收益债利差传染 (HY OAS ≥ 450bp 或 1M扩大>100bp)",
            "triggered": hy >= 450.0 or hy_1m >= 100.0,
            "current_text": f"{hy:.0f} bp (1M变化 {hy_1m:+.0f} bp)",
            "threshold_text": "≥ 450 bp 或单月扩大 ≥ 100 bp",
            "indicator_code": "us_hy_oas",
        },
        {
            "id": "cond_h100_rental",
            "title": "条件 3：GPU 抵押品贬值 (H100 租赁均价 < $2.0/hr 且下行)",
            "triggered": h100 < 2.0 and h100_3m_pct < 0,
            "current_text": f"${h100:.2f}/hr (3M变化 {h100_3m_pct:+.1f}%)",
            "threshold_text": "< $2.00/hr 并持续下行（<$1.50 接近违约线）",
            "indicator_code": "gpu_h100_hourly",
        },
        {
            "id": "cond_bank_contagion",
            "title": "条件 4：银行体系承压传染 (KBW 银行 1M 跑输标普 > 5pct)",
            "triggered": kbw <= -5.0,
            "current_text": f"{kbw:+.2f} pct",
            "threshold_text": "≤ -5.0 pct（危险线 ≤ -10pct）",
            "indicator_code": "kbw_spx_rel_1m",
        },
    ]

    triggered_count = sum(1 for c in conditions if c["triggered"])

    if triggered_count >= 3:
        scenario = "C"
        scenario_title = "情景 C：信用危机传染高危预警（2008 风险路径）"
        scenario_summary = "多个信用与银行体系传染条件同时触发，风险正从AI股权调整向私募信贷与银行资产负债表扩散。"
        probs = {"A": 15, "B": 35, "C": 50}
        level = "critical"
    elif triggered_count == 2:
        scenario = "B"
        scenario_title = "情景 B：泡沫破裂 + 温和衰退警示（2000 风险路径）"
        scenario_summary = "已触发 2/4 条升级信号，需密切防范资本开支削减与信用利差进一步扩散。"
        probs = {"A": 25, "B": 50, "C": 25}
        level = "warning"
    else:
        scenario = "A"
        scenario_title = (
            "情景 A：行业调整，局部存信用苗头"
            if triggered_count == 1
            else "情景 A：常规波动，暂未见系统性信用传染"
        )
        scenario_summary = (
            "风险仍集中在高杠杆单点企业与股权估值消化，广谱信用利差、银行股与实体就业尚未出现系统性传染证据。"
        )
        probs = {"A": 50, "B": 35, "C": 15}
        level = "warning" if triggered_count == 1 else "normal"

    # 6 Core Crisis Watchlist (1..5, 6a, 6b)
    core_rows = [
        {
            "num": "1",
            "indicator_code": "hyperscaler_capex",
            "name": "四大云厂商季度资本开支",
            "value_text": f"${capex:.1f}B",
            "green": "指引上调，环比正增长",
            "yellow": "指引持平，增速 <20%",
            "red": "≥2家下调指引或连续两季负增",
            "lamp": _snap("hyperscaler_capex").get("status", "normal"),
            "note": (_snap("hyperscaler_capex").get("extra") or {}).get("guidance_note", ""),
        },
        {
            "num": "2",
            "indicator_code": "neocloud_cds_spread",
            "name": "CoreWeave 5Y CDS / 信用利差",
            "value_text": f"{cw:.0f} bp",
            "green": "< 500 bp",
            "yellow": "500 – 1000 bp",
            "red": "> 1000 bp 或收益率 > 15%",
            "lamp": _snap("neocloud_cds_spread").get("status", "normal"),
            "note": (_snap("neocloud_cds_spread").get("extra") or {}).get("status_note", "AI信用链最薄弱环"),
        },
        {
            "num": "3",
            "indicator_code": "us_hy_oas",
            "name": "美国高收益债利差 (HY OAS)",
            "value_text": f"{hy:.0f} bp",
            "green": "< 400 bp",
            "yellow": "400–500 bp 或 1M 扩大 >100bp",
            "red": "> 600 bp",
            "lamp": _snap("us_hy_oas").get("status", "normal"),
            "note": f"近1月变化 {hy_1m:+.0f} bp",
        },
        {
            "num": "4",
            "indicator_code": "gpu_h100_hourly",
            "name": "H100 / SDH100RT 云端租价",
            "value_text": f"${h100:.2f}/hr",
            "green": "平稳或回升 (≥ $2.0)",
            "yellow": "3M 跌 >15% 或 < $2.0",
            "red": "< $1.5/hr (接近抵押违约线)",
            "lamp": _snap("gpu_h100_hourly").get("status", "normal"),
            "note": f"近3月变化 {h100_3m_pct:+.1f}%",
        },
        {
            "num": "5",
            "indicator_code": "kbw_spx_rel_1m",
            "name": "KBW 银行指数 vs 标普500 (1M)",
            "value_text": f"{kbw:+.2f} pct",
            "green": "跟随或跑赢大盘 (> -3pct)",
            "yellow": "1M 跑输标普 > 5pct",
            "red": "1M 跑输 > 10pct / 地区银行领跌",
            "lamp": "warning" if -5.0 < kbw <= -3.0 else _snap("kbw_spx_rel_1m").get("status", "normal"),
            "note": (_snap("kbw_spx_rel_1m").get("extra") or {}).get("note", ""),
        },
        {
            "num": "6a",
            "indicator_code": "kr_tw_chip_export_yoy",
            "name": "韩国/台湾半导体出口同比",
            "value_text": f"{krtw:+.1f}%",
            "green": "同比 > 10%",
            "yellow": "同比 0–10% 或环比连续下滑",
            "red": "同比转负并持续 2 个月",
            "lamp": _snap("kr_tw_chip_export_yoy").get("status", "normal"),
            "note": "高基数下同步关注季调环比与芯片单价",
        },
        {
            "num": "6b",
            "indicator_code": "us_initial_claims",
            "name": "美国初请失业金 (4周均值)",
            "value_text": f"{claims:.1f} 千人 (萨姆 {sahm:.2f})",
            "green": "4W均值 < 230k 且萨姆 < 0.3",
            "yellow": "4W均值 250–300k 或萨姆 ≥ 0.3",
            "red": "4W均值 > 300k 或萨姆 ≥ 0.5",
            "lamp": "critical"
            if sahm >= 0.5
            else _snap("us_initial_claims").get("status", "normal"),
            "note": "每周四劳工部公布",
        },
    ]

    capex_date = _snap("hyperscaler_capex").get("latest_date")
    capex_q = _format_quarter_label(capex_date)
    entity_ok = capex >= 150 and krtw > 10
    vix_val = _val("vix")
    wealth_stress = vix_val >= 25 or claims >= 250 or sahm >= 0.3

    if triggered_count >= 2:
        credit_detail = (
            f"CoreWeave CDS {cw:.0f}bp 与广谱指标共振（HY OAS {hy:.0f}bp、BDC 指数 {bdc:.1f}、银行相对强弱 {kbw:+.1f}pct），信用传染风险显著升温。"
        )
    elif cw >= 1000:
        credit_detail = (
            f"CoreWeave CDS {cw:.0f}bp 亮红灯，但 HY OAS {hy:.0f}bp、BDC 指数 {bdc:.1f}、银行相对强弱 {kbw:+.1f}pct 尚未共振。"
        )
    else:
        credit_detail = (
            f"CoreWeave CDS {cw:.0f}bp、HY OAS {hy:.0f}bp、BDC 指数 {bdc:.1f}、银行相对强弱 {kbw:+.1f}pct 均处于可控区间。"
        )

    # 3 Transmission Channels health
    channels = [
        {
            "id": "entity",
            "name": "通道 1：实体资本开支与供应链",
            "risk_level": "低" if entity_ok else "中",
            "status": "normal" if entity_ok else "warning",
            "detail": f"四大云厂 {capex_q} Capex ${capex:.1f}B，韩台出口同比 {krtw:+.1f}%，{'实体订单仍强' if entity_ok else '实体动能出现降温信号'}。",
        },
        {
            "id": "wealth",
            "name": "通道 2：权益财富效应与就业",
            "risk_level": "高" if (claims >= 300 or sahm >= 0.5) else ("中" if vix_val >= 22 or claims >= 240 else "低"),
            "status": "critical" if (claims >= 300 or sahm >= 0.5) else ("warning" if wealth_stress else "normal"),
            "detail": f"VIX {vix_val:.1f}，初请4W均值 {claims:.1f}k，萨姆规则 {sahm:.2f}，{'就业或波动率压力已显现' if wealth_stress else '消费就业韧性尚存'}。",
        },
        {
            "id": "credit",
            "name": "通道 3：信用与银行传染（危机分水岭）",
            "risk_level": "高（局部红灯）" if cw >= 1000 and triggered_count <= 1 else ("极高" if triggered_count >= 2 else "低"),
            "status": "critical" if triggered_count >= 2 else ("warning" if cw >= 1000 or bdc < 92 else "normal"),
            "detail": credit_detail,
        },
    ]

    return {
        "scenario": scenario,
        "scenario_title": scenario_title,
        "scenario_summary": scenario_summary,
        "level": level,
        "triggered_count": triggered_count,
        "total_conditions": len(conditions),
        "scenario_probs": probs,
        "conditions": conditions,
        "core_rows": core_rows,
        "channels": channels,
    }


def build_barometers(
    snapshots: dict[str, dict[str, Any]], crisis: dict[str, Any]
) -> list[dict[str, Any]]:
    """Build the 5 top-level executive composite barometers."""

    def _v(code: str, fallback: float = 0.0) -> float:
        s = snapshots.get(code) or {}
        return float(s["latest_value"]) if s.get("latest_value") is not None else fallback

    # 1. Global Liquidity
    us10 = _v("us_10y_yield", 4.2)
    dxy = _v("dxy", 104.0)
    nfci = _v("us_nfci", -0.3)
    tsf = _v("cn_tsf_yoy", 8.5)
    liq_score = max(0, min(100, round(68 - (us10 - 4.0) * 18 - (dxy - 102.0) * 3 - nfci * 25 + (tsf - 8.0) * 5)))
    liq_label = "温和偏松" if liq_score >= 60 else ("中性偏紧" if liq_score >= 42 else "流动性紧缩")
    liq_status = "normal" if liq_score >= 55 else ("warning" if liq_score >= 40 else "critical")

    # 2. A-Share Equity Risk Premium (ERP)
    erp = _v("ashare_erp", 5.8)
    pe = _v("csi300_pe_ttm", 13.0)
    erp_label = "高赔率配置区" if erp >= 5.5 else ("中性均衡区" if erp >= 3.8 else "估值偏拥挤")
    erp_status = "normal" if erp >= 3.8 else ("warning" if erp >= 3.0 else "critical")

    # 3. Market Risk Appetite + National Team Signal
    vix = _v("vix", 19.0)
    turnover = _v("ashare_turnover", 1.5)
    nt_ratio = _v("ashare_national_team_signal", 1.0)
    nt_regime = ((snapshots.get("ashare_national_team_signal") or {}).get("extra") or {}).get(
        "regime", "常态潜伏"
    )
    risk_status = "critical" if vix >= 35 else ("warning" if vix >= 25 else "normal")

    # 4. AI Compute Prosperity Index
    cpo = _v("ai_cpo_basket_cn", 130.0)
    dom = _v("ai_domestic_compute_cn", 135.0)
    us_ai = _v("ai_infra_basket_us", 125.0)
    capex = _v("hyperscaler_capex", 200.0)
    ai_comp = round((us_ai + cpo + dom) / 3.0, 1)
    ai_label = "景气扩张" if ai_comp >= 115 else ("高位震荡" if ai_comp >= 95 else "景气回落")

    # 5. Crisis Escalation Scoreboard
    trig = crisis["triggered_count"]
    total = crisis["total_conditions"]

    return [
        {
            "id": "global_liquidity",
            "title": "全球流动性状态",
            "value": f"{liq_score} / 100",
            "badge": liq_label,
            "status": liq_status,
            "subtext": f"美债10Y {us10:.2f}% · DXY {dxy:.1f} · NFCI {nfci:+.2f}",
            "target_tab": "markets",
        },
        {
            "id": "ashare_erp",
            "title": "A股股债性价比 (ERP)",
            "value": f"{erp:.2f}%",
            "badge": erp_label,
            "status": erp_status,
            "subtext": f"沪深300 PE {pe:.2f}x · 中债10Y {_v('cn_10y_yield'):.2f}%",
            "target_tab": "ashare",
        },
        {
            "id": "risk_and_national_team",
            "title": "风险偏好 & 国家队信号",
            "value": f"{nt_ratio:.2f}x",
            "badge": nt_regime,
            "status": risk_status,
            "subtext": f"两市成交 {turnover:.2f}万亿 · VIX {vix:.1f} · 布油 ${_v('brent_crude'):.1f}",
            "target_tab": "ashare",
        },
        {
            "id": "ai_compute_index",
            "title": "AI算力综合景气度",
            "value": f"{ai_comp:.1f}",
            "badge": ai_label,
            "status": "normal" if ai_comp >= 100 else "warning",
            "subtext": f"云厂Capex ${capex:.0f}B · H100 ${_v('gpu_h100_hourly'):.2f}/hr",
            "target_tab": "ai_compute",
        },
        {
            "id": "crisis_scoreboard",
            "title": "经济危机升级组合信号",
            "value": f"{trig} / {total}",
            "badge": f"情景 {crisis['scenario']}",
            "status": crisis["level"],
            "subtext": f"CoreWeave CDS {_v('neocloud_cds_spread'):.0f}bp · HY OAS {_v('us_hy_oas'):.0f}bp",
            "target_tab": "crisis",
        },
    ]


def build_category_summaries(snapshots: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for cat_id, meta in CATEGORY_META.items():
        items = [s for s in snapshots.values() if s["category"] == cat_id]
        crit = sum(1 for s in items if s["status"] == "critical")
        warn = sum(1 for s in items if s["status"] == "warning")
        live = sum(1 for s in items if s["source_status"] == "live")
        structured = sum(1 for s in items if s["source_status"] == "structured")
        summaries.append(
            {
                **meta,
                "total": len(items),
                "critical_count": crit,
                "warning_count": warn,
                "live_count": live,
                "structured_count": structured,
            }
        )
    return summaries


def build_section_conclusions(
    snapshots: dict[str, dict[str, Any]], crisis: dict[str, Any]
) -> dict[str, dict[str, Any]]:
    """Generate dynamic, data-grounded investment research conclusions for each of the 4 sectors."""

    def _v(code: str, default: float = 0.0) -> float:
        s = snapshots.get(code) or {}
        return float(s["latest_value"]) if s.get("latest_value") is not None else default

    def _snap(code: str) -> dict[str, Any]:
        return snapshots.get(code) or {}

    def _pct_delta(code: str) -> float:
        s = snapshots.get(code) or {}
        return float(s.get("delta_pct") or 0.0)

    # ==================== 1. 宏观经济结论 ====================
    pmi = _v("cn_pmi_mfg", 50.0)
    cn_cpi = _v("cn_cpi_yoy", 0.3)
    cn_ppi = _v("cn_ppi_yoy", -1.5)
    m2m1 = _v("cn_m2_m1_scissors", 5.0)
    tsf = _v("cn_tsf_yoy", 8.5)
    us_cpi = _v("us_cpi_yoy", 2.7)
    unrate = _v("us_unrate", 4.1)
    claims = _v("us_initial_claims", 200.0)
    sahm = _v("us_sahm_rule", 0.2)
    krtw = _v("kr_tw_chip_export_yoy", 30.0)
    y10_2 = _v("us_10y_2y_spread", 30.0)

    cn_growth_ok = pmi >= 50.0
    cn_deflation_pressure = cn_ppi <= -1.5 or cn_cpi <= 0.2
    us_recession_risk = sahm >= 0.5 or claims >= 260.0 or unrate >= 4.6
    us_inflation_risk = us_cpi >= 3.0

    if us_recession_risk:
        macro_status = "critical"
        macro_badge = "衰退风险升温"
        macro_headline = f"美国就业指标逼近衰退红线（萨姆 {sahm:.2f} / 初请 {claims:.1f}k），全球宏观进入防御周期。"
    elif cn_deflation_pressure or not cn_growth_ok or us_inflation_risk:
        macro_status = "warning"
        macro_badge = "温和修复 · 结构承压"
        macro_headline = (
            f"国内景气{'维持扩张' if cn_growth_ok else '仍在荣枯线下'}（PMI {pmi:.1f}）但工业价格偏弱（PPI {cn_ppi:+.2f}%），"
            f"美国就业韧性仍在（初请 {claims:.1f}k），东亚芯片出口高增支撑外需。"
        )
    else:
        macro_status = "normal"
        macro_badge = "中美韧性 · 实体偏强"
        macro_headline = f"中国制造扩张（PMI {pmi:.1f}）且美国就业稳健（萨姆 {sahm:.2f}），暂未见全球同步衰退信号。"

    macro_bullets = [
        f"国内增长与价格：官方制造业 PMI {pmi:.1f}（{'扩张区间' if cn_growth_ok else '收缩区间'}），CPI {cn_cpi:+.2f}% / PPI {cn_ppi:+.2f}%，{'上游通缩压力仍制约企业盈利弹性' if cn_deflation_pressure else '价格周期逐步企稳'}。",
        f"国内信用货币：社融存量同比 {tsf:.2f}%，M2-M1 剪刀差 {m2m1:.2f}pct（{'资金活化改善中' if m2m1 < 6.0 else '企业活期资金偏弱，待政策宽信用落地'}）。",
        f"海外周期与供应链：美国 CPI {us_cpi:.2f}%、失业率 {unrate:.2f}%、初请4周均值 {claims:.1f}k（萨姆 {sahm:.2f}），美债10Y-2Y利差 {y10_2:+.0f}bp；韩台半导体出口同比 {krtw:+.1f}% 印证实体科技订单景气。",
    ]
    macro_watch = "重点跟踪每周四美国初请失业金（守住 230k 以下）、国内 PPI 能否收窄至 -1% 以内，以及韩台半导体出口季调环比斜率。"

    # ==================== 2. 金融市场结论 ====================
    us10 = _v("us_10y_yield", 4.2)
    cn10 = _v("cn_10y_yield", 1.8)
    cn_us = _v("cn_us_10y_spread", -240.0)
    dxy = _v("dxy", 104.0)
    usdcnh = _v("usdcnh", 7.23)
    brent = _v("brent_crude", 74.0)
    gold = _v("gold_spot", 2900.0)
    cgr = _v("copper_gold_ratio", 1.52)
    vix = _v("vix", 19.0)
    hy = _v("us_hy_oas", 336.0)
    nfci = _v("us_nfci", -0.3)
    kbw = _v("kbw_spx_rel_1m", -3.8)
    bdc = _v("private_credit_bdc", 93.0)

    if hy >= 450.0 or vix >= 35.0 or kbw <= -10.0 or nfci >= 0.5:
        mkt_status = "critical"
        mkt_badge = "金融压力警报"
        mkt_headline = f"广谱信用或流动性出现紧张（HY OAS {hy:.0f}bp / VIX {vix:.1f} / 银行相对强弱 {kbw:+.2f}pct），优先控制风险敞口。"
    elif cn_us <= -220.0 or us10 >= 4.4 or brent >= 88.0 or brent <= 62.0 or vix >= 25.0 or kbw <= -5.0 or bdc < 92.0:
        mkt_status = "warning"
        mkt_badge = "汇率利差约束 · 信用可控"
        mkt_headline = (
            f"中美10Y利差倒挂至 {cn_us:.0f}bp 对人民币（{usdcnh:.3f}）形成温和约束；"
            f"但海外信用与金融环境仍属健康（HY OAS {hy:.0f}bp、NFCI {nfci:+.2f}、VIX {vix:.1f}），未现流动性恐慌。"
        )
    else:
        mkt_status = "normal"
        mkt_badge = "流动性友好 · 风险受控"
        mkt_headline = f"全球无风险利率温和（美债10Y {us10:.2f}%），信用利差低位（HY OAS {hy:.0f}bp），大类资产处于风险友好环境。"

    brent_comment = (
        "高于 88 美元警惕二次通胀冲击"
        if brent >= 88.0
        else ("跌破 62 美元提示全球需求走弱" if brent <= 62.0 else "处于 62–88 美元舒适区间，通胀与衰退双向风险温和")
    )
    mkt_bullets = [
        f"利率与汇率约束：美债10Y {us10:.2f}% / 中债10Y {cn10:.2f}%，中美利差 {cn_us:.0f}bp；美元指数 {dxy:.2f}，离岸人民币 {usdcnh:.4f}（{'接近 7.30 观察位' if usdcnh >= 7.25 else '运行平稳'}）。",
        f"大宗商品定价：布伦特原油 ${brent:.2f}/bbl（{brent_comment}）；黄金 ${gold:.1f}/oz，铜金比 {cgr:.3f}。",
        f"信用与银行压力：HY OAS {hy:.0f}bp、NFCI {nfci:+.2f}、私募信贷 BDC 指数 {bdc:.1f}、KBW银行 1M 相对标普 {kbw:+.2f}pct（{'暂未出现银行体系传染' if kbw > -5.0 else '银行股明显跑输，需高度警惕信用传导'}）。",
    ]
    mkt_watch = "核心盯盘：HY OAS 是否突破 400–450bp、KBW 银行单月跑输是否扩大至 -5pct 以下，以及布油与 USD/CNH 关键关口。"

    # ==================== 3. A股股市结论 ====================
    sh = _v("sh_index", 3460.0)
    csi300 = _v("csi300", 4080.0)
    star50 = _v("star50", 1080.0)
    style_ratio = _v("csi1000_csi300_ratio", 1.58)
    style_delta = _pct_delta("csi1000_csi300_ratio")
    pe = _v("csi300_pe_ttm", 12.9)
    pe_pct = _snap("csi300_pe_ttm").get("percentile") or 50.0
    erp = _v("ashare_erp", 5.9)
    turnover = _v("ashare_turnover", 1.5)
    up_ratio = _v("ashare_up_ratio", 55.0)
    margin = _v("margin_balance", 1.95)
    nt_val = _v("ashare_national_team_signal", 1.0)
    nt_extra = _snap("ashare_national_team_signal").get("extra") or {}
    nt_regime = nt_extra.get("regime", "常态潜伏")
    nt_yi = nt_extra.get("total_turnover_yi")

    if erp >= 5.5 and nt_val >= 1.35:
        as_status = "normal"
        as_badge = "高赔率区 · 托底信号显现"
        as_headline = (
            f"A股股债性价比 ERP 达 {erp:.2f}%（高于 5.5% 配置线），叠加国家队宽基 ETF {nt_regime}（{nt_val:.2f}x），"
            f"下行赔率保护较厚，中长期具备配置价值。"
        )
    elif erp <= 3.5 or turnover >= 2.2:
        as_status = "warning"
        as_badge = "情绪偏热 · 关注拥挤度"
        as_headline = f"A股估值性价比收窄（ERP {erp:.2f}%）或成交显著过热（{turnover:.2f}万亿），短线需防高波动分歧。"
    elif turnover <= 0.75:
        as_status = "warning"
        as_badge = "缩量磨底 · 等待放量"
        as_headline = f"两市成交回落至 {turnover:.2f}万亿地量区，虽 ERP {erp:.2f}% 估值偏低，仍需增量资金破局。"
    else:
        as_status = "normal"
        as_badge = "量价均衡 · 结构轮动"
        as_headline = f"上证 {sh:.1f} / 沪深300 {csi300:.1f} 运行平稳，ERP {erp:.2f}% 赔率合理，两市成交 {turnover:.2f}万亿支撑结构性行情。"

    nt_detail = (
        f"7只宽基ETF合计成交 {nt_yi} 亿元（放量 {nt_val:.2f}x，{nt_regime}）"
        if nt_yi is not None
        else f"宽基ETF放量倍数 {nt_val:.2f}x（{nt_regime}）"
    )
    style_desc = "小盘成长略占优" if style_delta > 0.15 else ("大盘权重/红利占优" if style_delta < -0.15 else "大小盘风格均衡")
    as_bullets = [
        f"估值与赔率：沪深300 PE-TTM {pe:.2f}x（历史 {pe_pct:.0f}% 分位），股债性价比 ERP {erp:.2f}%（{'高赔率底部配置区' if erp >= 5.5 else ('中性区间' if erp >= 3.5 else '偏拥挤')}）。",
        f"量能、情绪与杠杆：两市日成交额 {turnover:.2f}万亿元，全市场上涨家数占比 {up_ratio:.1f}%，两市融资余额 {margin:.3f}万亿元。",
        f"国家队与风格轮动：{nt_detail}；科创50 {star50:.1f}，中证1000/沪深300 比值 {style_ratio:.3f}（{style_desc}）。",
    ]
    as_watch = "核心盯盘：国家队宽基 ETF 是否在回调日持续放量 ≥1.8x 强化底部支撑、两市成交能否稳定在 1.2 万亿以上，以及科创50相对沪深300的弹性。"

    # ==================== 4. AI算力与信用链结论 ====================
    capex = _v("hyperscaler_capex", 201.9)
    tsmc = _v("tsmc_rev_yoy", 35.0)
    sox = _v("sox_index", 5680.0)
    nvda = _v("nvda_price", 146.5)
    us_ai = _v("ai_infra_basket_us", 128.0)
    cpo = _v("ai_cpo_basket_cn", 139.0)
    dom_ai = _v("ai_domestic_compute_cn", 144.0)
    h100 = _v("gpu_h100_hourly", 3.58)
    token = _v("llm_token_cost_idx", 6.4)
    cw = _v("neocloud_cds_spread", 1120.0)

    if cw >= 1000.0 and h100 < 2.0:
        ai_status = "critical"
        ai_badge = "算力通缩 + 信用红灯"
        ai_headline = f"H100 租价跌破 ${h100:.2f}/hr 且 CoreWeave CDS 高达 {cw:.0f}bp，AI 算力链条已进入抵押品贬值与违约高危区。"
    elif cw >= 1000.0:
        ai_status = "warning"
        ai_badge = "景气尚强 · 局部信用红灯"
        ai_headline = (
            f"产业基本面依然强劲（云厂 Capex ${capex:.1f}B、台积电营收 +{tsmc:.1f}%、H100 租价 ${h100:.2f}/hr），"
            f"但高杠杆新兴云信用亮红灯（CoreWeave CDS {cw:.0f}bp），呈「基本面强 + 尾部信用分化」格局。"
        )
    elif h100 < 2.0 or tsmc < 15.0:
        ai_status = "warning"
        ai_badge = "增速换挡 · 关注盈利兑现"
        ai_headline = f"台积电营收增速（+{tsmc:.1f}%）或 GPU 租价（${h100:.2f}/hr）出现降温苗头，需验证云厂下一季 Capex 指引。"
    else:
        ai_status = "normal"
        ai_badge = "高景气扩张 · 信用稳健"
        ai_headline = f"云厂 Capex ${capex:.1f}B 与台积电 +{tsmc:.1f}% 共振扩张，海内外算力板块与现货租价均维持健康。"

    capex_date = _snap("hyperscaler_capex").get("latest_date")
    capex_q = _format_quarter_label(capex_date)
    next_yr = _next_year_label(capex_date)
    ai_bullets = [
        f"需求与供给硬核验证：北美四大云厂 {capex_q} Capex 合计 ${capex:.1f}B，台积电月度营收同比 +{tsmc:.1f}%，上游晶圆与算力资本开支尚未转向。",
        f"海内外资本市场映射：费城半导体 SOX {sox:.1f}、NVDA ${nvda:.2f}、海外算力篮子 {us_ai:.1f}；A股光模块/CPO 指数 {cpo:.1f}，国产算力指数 {dom_ai:.1f}。",
        f"现货价格与信用链条：H100 租价 ${h100:.2f}/hr（{'远离 $1.5 违约线' if h100 >= 2.0 else '接近预警/违约敏感区'}），旗舰 LLM 输出成本 ${token:.2f}/1M tok；CoreWeave 5Y CDS {cw:.0f}bp（{'已处 >1000bp 困境债红灯区，警惕向私募信贷外溢' if cw >= 1000 else '信用利差受控'}）。",
    ]
    ai_watch = f"核心盯盘：下一季四大云厂 {next_yr} Capex 指引措辞、CoreWeave 违约/重组动向是否扩散至甲骨文/私募信贷，以及 H100 租价是否守住 $2.0/hr。"

    return {
        "macro": {
            "category": "macro",
            "title": "宏观经济研判结论",
            "badge": macro_badge,
            "status": macro_status,
            "headline": macro_headline,
            "bullets": macro_bullets,
            "watchpoint": macro_watch,
        },
        "markets": {
            "category": "markets",
            "title": "金融市场研判结论",
            "badge": mkt_badge,
            "status": mkt_status,
            "headline": mkt_headline,
            "bullets": mkt_bullets,
            "watchpoint": mkt_watch,
        },
        "ashare": {
            "category": "ashare",
            "title": "A股股市研判结论",
            "badge": as_badge,
            "status": as_status,
            "headline": as_headline,
            "bullets": as_bullets,
            "watchpoint": as_watch,
        },
        "ai_compute": {
            "category": "ai_compute",
            "title": "AI算力与信用链研判结论",
            "badge": ai_badge,
            "status": ai_status,
            "headline": ai_headline,
            "bullets": ai_bullets,
            "watchpoint": ai_watch,
        },
    }


def build_executive_conclusion(
    snapshots: dict[str, dict[str, Any]],
    crisis: dict[str, Any],
    section_conclusions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Synthesize a top-level cross-market regime verdict across all 4 sectors and crisis monitor."""
    trig = crisis["triggered_count"]
    total = crisis["total_conditions"]
    erp = float((snapshots.get("ashare_erp") or {}).get("latest_value") or 0.0)
    nt_val = float((snapshots.get("ashare_national_team_signal") or {}).get("latest_value") or 1.0)
    nt_regime = ((snapshots.get("ashare_national_team_signal") or {}).get("extra") or {}).get("regime", "常态潜伏")
    cw = float((snapshots.get("neocloud_cds_spread") or {}).get("latest_value") or 0.0)
    hy = float((snapshots.get("us_hy_oas") or {}).get("latest_value") or 0.0)
    brent = float((snapshots.get("brent_crude") or {}).get("latest_value") or 0.0)

    if trig >= 3:
        status = "critical"
        stance = "防御避险优先 · 系统性信用传染高危"
        headline = f"危机升级组合信号已触发 {trig}/{total} 条（情景 {crisis['scenario']}），风险正从单点信用向广谱金融体系扩散，建议严格降杠杆、提高现金与黄金防御比重。"
    elif trig == 2:
        status = "warning"
        stance = "中性偏防御 · 防范科技衰退扩散"
        headline = f"危机升级组合信号触发 {trig}/{total} 条（情景 {crisis['scenario']}），建议控制高估值高杠杆科技敞口，紧盯信用利差与银行股表现。"
    else:
        status = "normal" if trig == 0 else "warning"
        stance = "结构性配置 · 紧盯局部信用红灯" if trig == 1 else "温和风险偏好 · 均衡配置"
        headline = (
            f"跨市场主基调为「实体与A股赔率偏稳、AI尾部信用局部承压」："
            f"危机组合信号仅触发 {trig}/{total} 条（CoreWeave CDS {cw:.0f}bp 单点红灯，HY OAS {hy:.0f}bp 未传染），"
            f"布油 ${brent:.1f} 温和；A股 ERP {erp:.2f}% 叠加国家队 {nt_regime}（{nt_val:.2f}x）提供下方保护。"
        )

    highlights = [
        f"宏观：{section_conclusions['macro']['badge']} — {section_conclusions['macro']['headline']}",
        f"金融：{section_conclusions['markets']['badge']} — {section_conclusions['markets']['headline']}",
        f"A股：{section_conclusions['ashare']['badge']} — {section_conclusions['ashare']['headline']}",
        f"AI算力：{section_conclusions['ai_compute']['badge']} — {section_conclusions['ai_compute']['headline']}",
    ]

    return {
        "stance": stance,
        "status": status,
        "headline": headline,
        "highlights": highlights,
        "crisis_note": f"危机推演结论：{crisis['scenario_title']}（情景概率 A {crisis['scenario_probs']['A']}% / B {crisis['scenario_probs']['B']}% / C {crisis['scenario_probs']['C']}%）。",
    }


def apply_ai_analysis_override(
    section_conclusions: dict[str, dict[str, Any]],
    executive_conclusion: dict[str, Any],
    analysis_path: Path | None,
    *,
    as_of_now: datetime | None = None,
    default_max_age_days: int = 14,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any]]:
    """Overlay Antigravity-authored AI analysis from config/ai_analysis.json when valid and fresh.

    Falls back silently to the rule-based Python conclusions if the file is missing, malformed,
    or older than `valid_days` (default 14 days).
    """
    import json

    merged_sections: dict[str, dict[str, Any]] = {
        k: {**v, "bullets": list(v.get("bullets") or []), "analysis_mode": "rule_engine"}
        for k, v in section_conclusions.items()
    }
    merged_exec: dict[str, Any] = {
        **executive_conclusion,
        "highlights": list(executive_conclusion.get("highlights") or []),
        "analysis_meta": {
            "mode": "rule_engine",
            "source_label": "规则引擎自动合成",
            "generated_at": None,
            "as_of_date": None,
        },
    }

    if not analysis_path or not analysis_path.exists():
        return merged_sections, merged_exec

    try:
        payload = json.loads(analysis_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return merged_sections, merged_exec
    except Exception:
        return merged_sections, merged_exec

    now_utc = as_of_now or datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)

    valid_days = default_max_age_days
    try:
        raw_vd = payload.get("valid_days")
        if raw_vd is not None:
            valid_days = max(1, int(raw_vd))
    except (TypeError, ValueError):
        valid_days = default_max_age_days

    raw_ts = str(payload.get("generated_at") or payload.get("as_of_date") or "").strip()
    if not raw_ts:
        return merged_sections, merged_exec

    parsed_dt: datetime | None = None
    try:
        iso_str = raw_ts.replace("Z", "+00:00")
        if len(iso_str) == 10:
            parsed_dt = datetime.strptime(iso_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        else:
            parsed_dt = datetime.fromisoformat(iso_str)
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return merged_sections, merged_exec

    age_days = (now_utc - parsed_dt).total_seconds() / 86400.0
    if age_days > valid_days:
        return merged_sections, merged_exec

    valid_statuses = {"normal", "warning", "critical"}
    as_of_date = str(payload.get("as_of_date") or raw_ts[:10]).strip()
    source_label = str(payload.get("source_label") or "Antigravity AI 深度研判").strip()

    applied_any = False

    ai_sections = payload.get("section_conclusions")
    if isinstance(ai_sections, dict):
        for cat_id, base_sec in merged_sections.items():
            ov = ai_sections.get(cat_id)
            if not isinstance(ov, dict):
                continue
            sec_applied = False
            if isinstance(ov.get("badge"), str) and ov["badge"].strip():
                base_sec["badge"] = ov["badge"].strip()
                sec_applied = True
            if ov.get("status") in valid_statuses:
                base_sec["status"] = ov["status"]
                sec_applied = True
            if isinstance(ov.get("headline"), str) and ov["headline"].strip():
                base_sec["headline"] = ov["headline"].strip()
                sec_applied = True
            raw_bullets = ov.get("bullets")
            if isinstance(raw_bullets, list):
                clean_bullets = [str(b).strip() for b in raw_bullets if str(b).strip()]
                if clean_bullets:
                    base_sec["bullets"] = clean_bullets
                    sec_applied = True
            if isinstance(ov.get("watchpoint"), str) and ov["watchpoint"].strip():
                base_sec["watchpoint"] = ov["watchpoint"].strip()
                sec_applied = True
            if sec_applied:
                base_sec["analysis_mode"] = "antigravity_ai"
                base_sec["as_of_date"] = as_of_date
                applied_any = True

    ai_exec = payload.get("executive_conclusion")
    if isinstance(ai_exec, dict):
        if isinstance(ai_exec.get("stance"), str) and ai_exec["stance"].strip():
            merged_exec["stance"] = ai_exec["stance"].strip()
            applied_any = True
        if ai_exec.get("status") in valid_statuses:
            merged_exec["status"] = ai_exec["status"]
            applied_any = True
        if isinstance(ai_exec.get("headline"), str) and ai_exec["headline"].strip():
            merged_exec["headline"] = ai_exec["headline"].strip()
            applied_any = True
        if isinstance(ai_exec.get("crisis_note"), str) and ai_exec["crisis_note"].strip():
            merged_exec["crisis_note"] = ai_exec["crisis_note"].strip()
            applied_any = True
        raw_hl = ai_exec.get("highlights")
        if isinstance(raw_hl, list):
            clean_hl = [str(h).strip() for h in raw_hl if str(h).strip()]
            if clean_hl:
                merged_exec["highlights"] = clean_hl
                applied_any = True

    if applied_any:
        merged_exec["analysis_meta"] = {
            "mode": "antigravity_ai",
            "source_label": source_label,
            "generated_at": payload.get("generated_at") or raw_ts,
            "as_of_date": as_of_date,
            "valid_days": valid_days,
        }

    return merged_sections, merged_exec


