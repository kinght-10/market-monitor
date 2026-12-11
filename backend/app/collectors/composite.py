from __future__ import annotations

from datetime import datetime, timedelta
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


def recompute_cross_source_derived(db: Database) -> list[dict[str, Any]]:
    """Recompute derived indicators that combine data from different upstream sources."""
    series_map = db.get_all_series_map()
    derived_records: list[dict[str, Any]] = []

    # 1. CN-US 10Y spread (bp)
    cn10 = {p["date"]: (p["value"], p["source_status"]) for p in series_map.get("cn_10y_yield", [])}
    us10 = {p["date"]: (p["value"], p["source_status"]) for p in series_map.get("us_10y_yield", [])}
    for dt in sorted(set(cn10.keys()) & set(us10.keys())):
        c_val, c_src = cn10[dt]
        u_val, u_src = us10[dt]
        status = "live" if (c_src == "live" or u_src == "live") else "seed"
        derived_records.append(
            {
                "indicator_code": "cn_us_10y_spread",
                "obs_date": dt,
                "value": round((c_val - u_val) * 100.0, 0),
                "source_status": status,
            }
        )

    # 2. A-share ERP = 100 / CSI300_PE - CN10Y (%)
    pe_map = {p["date"]: (p["value"], p["source_status"]) for p in series_map.get("csi300_pe_ttm", [])}
    for dt in sorted(set(pe_map.keys()) & set(cn10.keys())):
        p_val, p_src = pe_map[dt]
        c_val, c_src = cn10[dt]
        if p_val > 0:
            status = "live" if (p_src == "live" or c_src == "live") else "seed"
            derived_records.append(
                {
                    "indicator_code": "ashare_erp",
                    "obs_date": dt,
                    "value": round((100.0 / p_val) - c_val, 2),
                    "source_status": status,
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

    # 3 Transmission Channels health
    channels = [
        {
            "id": "entity",
            "name": "通道 1：实体资本开支与供应链",
            "risk_level": "低" if (capex >= 150 and krtw > 10) else "中",
            "status": "normal" if (capex >= 150 and krtw > 10) else "warning",
            "detail": f"四大云厂 Q3 Capex ${capex:.1f}B，韩台出口同比 {krtw:+.1f}%，实体订单仍强。",
        },
        {
            "id": "wealth",
            "name": "通道 2：权益财富效应与就业",
            "risk_level": "中" if _val("vix") >= 22 or claims >= 240 else "低",
            "status": "warning" if (_val("vix") >= 25 or claims >= 250 or sahm >= 0.3) else "normal",
            "detail": f"VIX {_val('vix'):.1f}，初请4W均值 {claims:.1f}k，萨姆规则 {sahm:.2f}，消费就业韧性尚存。",
        },
        {
            "id": "credit",
            "name": "通道 3：信用与银行传染（危机分水岭）",
            "risk_level": "高（局部红灯）" if cw >= 1000 and triggered_count <= 1 else ("极高" if triggered_count >= 2 else "低"),
            "status": "critical" if triggered_count >= 2 else ("warning" if cw >= 1000 or bdc < 92 else "normal"),
            "detail": f"CoreWeave CDS {cw:.0f}bp 亮红灯，但 HY OAS {hy:.0f}bp、BDC 指数 {bdc:.1f}、银行相对强弱 {kbw:+.1f}pct 尚未共振。",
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
