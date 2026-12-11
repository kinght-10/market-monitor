from __future__ import annotations

import math
import random
from datetime import date, timedelta
from typing import Any


def _trading_dates(start: date, end: date) -> list[str]:
    dates: list[str] = []
    cur = start
    while cur <= end:
        if cur.weekday() < 5:
            dates.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return dates


def _monthly_dates(start_year: int, start_month: int, count: int) -> list[str]:
    out: list[str] = []
    y, m = start_year, start_month
    for _ in range(count):
        # Use 28th of month for clean month ordering
        out.append(f"{y:04d}-{m:02d}-28")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


def _weekly_dates(start: date, end: date) -> list[str]:
    out: list[str] = []
    cur = start
    while cur <= end:
        if cur.weekday() == 3:  # Thursday
            out.append(cur.strftime("%Y-%m-%d"))
        cur += timedelta(days=1)
    return out


def _smooth_walk(
    n: int,
    start_val: float,
    end_val: float,
    volatility: float,
    seed: int,
    low: float | None = None,
    high: float | None = None,
    wave_amp: float = 0.0,
) -> list[float]:
    """Generate a realistic deterministic Brownian bridge from start_val to end_val."""
    rng = random.Random(seed)
    if n <= 1:
        return [end_val]
    noise = [0.0]
    for _ in range(1, n):
        noise.append(noise[-1] + rng.gauss(0.0, volatility))
    # Bridge adjustment so series ends cleanly at end_val
    vals: list[float] = []
    for i in range(n):
        t = i / (n - 1)
        bridge = noise[i] - t * noise[-1]
        wave = wave_amp * math.sin(t * math.pi * 3.2)
        v = start_val + (end_val - start_val) * t + bridge + wave
        if low is not None:
            v = max(low, v)
        if high is not None:
            v = min(high, v)
        vals.append(v)
    vals[-1] = end_val
    return vals


def build_seed_observations() -> list[dict[str, Any]]:
    """Build realistic 18-month historical baseline aligned with 2026-11/12 market context.

    Every record is explicitly tagged source_status='seed' and is automatically
    superseded whenever live or structured collectors succeed.
    """
    end_dt = date(2026, 12, 11)
    start_dt = date(2025, 6, 2)
    daily = _trading_dates(start_dt, end_dt)
    weekly = _weekly_dates(start_dt, end_dt)
    monthly = _monthly_dates(2025, 6, 18)  # 2025-06 .. 2026-11

    records: list[dict[str, Any]] = []

    def add_series(
        code: str,
        dates: list[str],
        values: list[float],
        decimals: int = 2,
        extra_last: dict[str, Any] | None = None,
    ) -> None:
        for i, (dt, val) in enumerate(zip(dates, values)):
            rec: dict[str, Any] = {
                "indicator_code": code,
                "obs_date": dt,
                "value": round(val, decimals),
                "source_status": "seed",
            }
            if extra_last and i == len(dates) - 1:
                rec["extra"] = extra_last
            records.append(rec)

    # ---------- 1. MACRO (Monthly / Weekly / Daily) ----------
    add_series("cn_pmi_mfg", monthly, _smooth_walk(len(monthly), 49.7, 50.3, 0.35, 101, 48.2, 51.8), 1)
    add_series("cn_cpi_yoy", monthly, _smooth_walk(len(monthly), 0.3, 0.45, 0.18, 102, -0.4, 1.4), 2)
    add_series("cn_ppi_yoy", monthly, _smooth_walk(len(monthly), -2.4, -1.65, 0.32, 103, -3.5, 0.5), 2)
    add_series("cn_m2_m1_scissors", monthly, _smooth_walk(len(monthly), 7.8, 5.1, 0.55, 104, 2.5, 10.5), 2)
    add_series("cn_tsf_yoy", monthly, _smooth_walk(len(monthly), 8.2, 8.6, 0.22, 105, 7.2, 9.8), 2)
    add_series("us_cpi_yoy", monthly, _smooth_walk(len(monthly), 2.9, 2.65, 0.14, 106, 2.1, 3.6), 2)
    add_series("us_unrate", monthly, _smooth_walk(len(monthly), 4.1, 4.15, 0.08, 107, 3.7, 4.7), 2)
    add_series("us_sahm_rule", monthly, _smooth_walk(len(monthly), 0.22, 0.18, 0.05, 108, 0.05, 0.45), 2)
    add_series(
        "us_initial_claims",
        weekly,
        _smooth_walk(len(weekly), 226.0, 198.5, 5.5, 109, 185.0, 265.0),
        1,
        extra_last={"latest_week_k": 201.0, "threshold_note": "4周均值低于230k，就业保持韧性"},
    )
    add_series("us_10y_2y_spread", daily, _smooth_walk(len(daily), 24.0, 38.0, 3.8, 110, -35.0, 85.0), 0)

    # ---------- 2. FINANCIAL MARKETS (Daily / Weekly) ----------
    us10y = _smooth_walk(len(daily), 4.32, 4.24, 0.045, 201, 3.65, 4.85, wave_amp=0.12)
    cn10y = _smooth_walk(len(daily), 1.92, 1.78, 0.018, 202, 1.62, 2.25)
    add_series("us_10y_yield", daily, us10y, 2)
    add_series("cn_10y_yield", daily, cn10y, 2)
    add_series("cn_us_10y_spread", daily, [(c - u) * 100.0 for c, u in zip(cn10y, us10y)], 0)

    add_series("dxy", daily, _smooth_walk(len(daily), 103.4, 104.2, 0.35, 203, 98.5, 108.5), 2)
    add_series("usdcnh", daily, _smooth_walk(len(daily), 7.21, 7.235, 0.014, 204, 7.02, 7.36), 4)
    add_series("brent_crude", daily, _smooth_walk(len(daily), 78.5, 73.8, 1.15, 205, 62.0, 92.0, wave_amp=3.5), 2)
    gold = _smooth_walk(len(daily), 2680.0, 2945.0, 22.0, 206, 2480.0, 3150.0)
    copper = _smooth_walk(len(daily), 4.35, 4.48, 0.055, 207, 3.85, 5.10)
    add_series("gold_spot", daily, gold, 1)
    add_series("copper_gold_ratio", daily, [(c / g) * 1000.0 for c, g in zip(copper, gold)], 3)

    add_series("vix", daily, _smooth_walk(len(daily), 16.5, 19.4, 1.15, 208, 12.0, 34.0, wave_amp=2.2), 2)
    add_series(
        "us_hy_oas",
        daily,
        _smooth_walk(len(daily), 315.0, 336.0, 7.5, 209, 265.0, 445.0),
        0,
        extra_last={"history_ref": "2022峰值~600bp，2020~1100bp，2008~2000bp"},
    )
    add_series("us_nfci", weekly, _smooth_walk(len(weekly), -0.46, -0.34, 0.04, 210, -0.65, 0.20), 2)
    add_series(
        "kbw_spx_rel_1m",
        daily,
        _smooth_walk(len(daily), 1.4, -3.85, 0.65, 211, -9.5, 8.5, wave_amp=1.8),
        2,
        extra_last={
            "bkx_1m_pct": -5.1,
            "spx_1m_pct": -1.25,
            "kre_1m_pct": -5.8,
            "note": "较8月高点回落后企稳，暂未触发-5pct单月跑输预警",
        },
    )
    add_series(
        "private_credit_bdc",
        daily,
        _smooth_walk(len(daily), 100.0, 93.4, 0.75, 212, 86.0, 108.0),
        1,
        extra_last={"components": "BIZD / ARCC / OBDC 等权", "drawdown_from_60d_high_pct": -6.2},
    )

    # ---------- 3. A-SHARE MARKET (Daily) ----------
    sh = _smooth_walk(len(daily), 3280.0, 3468.5, 26.0, 301, 2950.0, 3720.0, wave_amp=65.0)
    csi300 = _smooth_walk(len(daily), 3890.0, 4082.4, 32.0, 302, 3450.0, 4380.0, wave_amp=75.0)
    star50 = _smooth_walk(len(daily), 965.0, 1086.2, 14.0, 303, 810.0, 1260.0, wave_amp=38.0)
    csi1000 = _smooth_walk(len(daily), 6020.0, 6485.0, 65.0, 304, 5200.0, 7200.0, wave_amp=140.0)
    pe = _smooth_walk(len(daily), 12.25, 12.95, 0.14, 305, 10.8, 15.2)

    add_series("sh_index", daily, sh, 2)
    add_series("csi300", daily, csi300, 2)
    add_series("star50", daily, star50, 2)
    add_series("csi1000_csi300_ratio", daily, [a / b for a, b in zip(csi1000, csi300)], 3)
    add_series("csi300_pe_ttm", daily, pe, 2)
    add_series("ashare_erp", daily, [(100.0 / p) - c for p, c in zip(pe, cn10y)], 2)
    add_series("ashare_turnover", daily, _smooth_walk(len(daily), 1.18, 1.54, 0.12, 306, 0.65, 2.45), 2)
    add_series("ashare_up_ratio", daily, _smooth_walk(len(daily), 52.0, 58.4, 9.5, 307, 14.0, 88.0), 1)
    add_series("margin_balance", daily, _smooth_walk(len(daily), 1.78, 1.965, 0.014, 308, 1.58, 2.15), 3)

    # National Team 7-ETF composite turnover surge signal (with occasional intervention spikes)
    nt_rng = random.Random(309)
    nt_vals: list[float] = []
    for i in range(len(daily)):
        base = 0.96 + nt_rng.gauss(0.0, 0.14)
        # Simulate periodic defensive spikes on market pullbacks
        if i in (62, 134, 215, len(daily) - 18):
            base = nt_rng.uniform(1.85, 2.35)
        elif i in (63, 135, len(daily) - 4):
            base = nt_rng.uniform(1.42, 1.65)
        nt_vals.append(max(0.55, min(2.65, base)))
    nt_vals[-1] = 1.48  # Mild supportive volume signal
    add_series(
        "ashare_national_team_signal",
        daily,
        nt_vals,
        2,
        extra_last={
            "raw_vol_ratio": 1.48,
            "total_turnover_yi": 298.6,
            "ma20_turnover_yi": 201.8,
            "csi300_pct_chg": -0.35,
            "regime": "温和托盘放量",
            "top_etfs_yi": {
                "华泰柏瑞沪深300ETF": 96.4,
                "易方达沪深300ETF": 52.8,
                "华夏上证50ETF": 44.2,
                "南方中证500ETF": 41.5,
                "华夏沪深300ETF": 33.9,
            },
        },
    )

    # ---------- 4. AI COMPUTE & CREDIT CHAIN (Daily) ----------
    add_series("sox_index", daily, _smooth_walk(len(daily), 5120.0, 5685.0, 75.0, 401, 4150.0, 6580.0, wave_amp=260.0), 1)
    add_series(
        "nvda_price",
        daily,
        _smooth_walk(len(daily), 138.0, 146.5, 3.2, 402, 108.0, 198.0, wave_amp=14.0),
        2,
        extra_last={"drawdown_from_high_pct": -24.2, "note": "较10月阶段高点回撤后震荡筑底"},
    )
    add_series("ai_infra_basket_us", daily, _smooth_walk(len(daily), 100.0, 128.4, 2.1, 403, 86.0, 154.0, wave_amp=8.0), 1)
    add_series("ai_cpo_basket_cn", daily, _smooth_walk(len(daily), 100.0, 139.6, 2.8, 404, 82.0, 168.0, wave_amp=11.0), 1)
    add_series("ai_domestic_compute_cn", daily, _smooth_walk(len(daily), 100.0, 144.2, 3.1, 405, 84.0, 172.0, wave_amp=12.0), 1)
    add_series(
        "llm_token_cost_idx",
        daily,
        _smooth_walk(len(daily), 12.5, 6.40, 0.12, 406, 4.5, 14.0),
        2,
        extra_last={"sample_count": 7, "note": "主流旗舰模型百万输出 Token 中位价持续下探"},
    )

    return records
