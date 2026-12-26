from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from typing import Any

from .metrics_catalog import CATEGORY_META, INDICATORS

LAMP_EMOJI = {
    "normal": "🟢 正常",
    "warning": "🟡 警惕",
    "critical": "🔴 危险",
}

SOURCE_LABEL = {
    "live": "实时采集",
    "structured": "结构化追踪",
    "cached": "历史缓存",
    "seed": "基线样本",
}


def build_csv_report(snapshots: dict[str, dict[str, Any]]) -> str:
    """Generate UTF-8 BOM CSV compatible with Excel directly."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "维度",
            "子模块",
            "指标代码",
            "指标名称",
            "最新值",
            "单位",
            "较上期变化",
            "涨跌幅(%)",
            "近1月变化",
            "历史分位(%)",
            "预警状态",
            "状态说明",
            "数据日期",
            "来源模式",
            "数据源",
        ]
    )
    for spec in INDICATORS:
        s = snapshots.get(spec.code) or {}
        cat_name = CATEGORY_META[spec.category]["name"]
        writer.writerow(
            [
                cat_name,
                spec.sub_category,
                spec.code,
                spec.name,
                s.get("latest_value", ""),
                spec.unit,
                s.get("delta", ""),
                s.get("delta_pct", ""),
                s.get("delta_1m", ""),
                s.get("percentile", ""),
                LAMP_EMOJI.get(s.get("status", "normal"), "🟢 正常"),
                s.get("status_reason", ""),
                s.get("latest_date", ""),
                SOURCE_LABEL.get(s.get("source_status", "seed"), s.get("source_status", "")),
                spec.source_name,
            ]
        )
    return "\ufeff" + buf.getvalue()


def build_json_report(
    barometers: list[dict[str, Any]],
    crisis_monitor: dict[str, Any],
    snapshots: dict[str, dict[str, Any]],
    alerts: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    executive_conclusion: dict[str, Any] | None = None,
    section_conclusions: dict[str, dict[str, Any]] | None = None,
) -> str:
    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "indicator_count": len(INDICATORS),
        "executive_conclusion": executive_conclusion,
        "section_conclusions": section_conclusions,
        "barometers": barometers,
        "crisis_monitor": crisis_monitor,
        "alerts": alerts,
        "indicators": [
            {k: v for k, v in (snapshots.get(spec.code) or {}).items() if k != "sparkline"}
            for spec in INDICATORS
        ],
        "recent_runs": runs[:5],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def build_markdown_report(
    barometers: list[dict[str, Any]],
    crisis_monitor: dict[str, Any],
    snapshots: dict[str, dict[str, Any]],
    alerts: list[dict[str, Any]],
    executive_conclusion: dict[str, Any] | None = None,
    section_conclusions: dict[str, dict[str, Any]] | None = None,
) -> str:
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    live_cnt = sum(1 for s in snapshots.values() if s.get("source_status") == "live")
    struct_cnt = sum(1 for s in snapshots.values() if s.get("source_status") == "structured")
    seed_cnt = sum(1 for s in snapshots.values() if s.get("source_status") == "seed")

    lines: list[str] = [
        f"# MarketPulse 跨市场投研指标监控日报",
        "",
        f"> 生成时间：{now_str} ｜ 指标总数：{len(INDICATORS)} 项（实时 {live_cnt} / 结构化追踪 {struct_cnt} / 基线 {seed_cnt}）",
        "",
    ]

    if executive_conclusion:
        meta = executive_conclusion.get("analysis_meta") or {}
        engine_label = meta.get("source_label") or "规则引擎自动合成"
        as_of = meta.get("as_of_date")
        engine_line = f"{engine_label}（基准日 `{as_of}`）" if as_of else engine_label
        lines.extend(
            [
                "## 核心总览结论",
                "",
                f"- **研判引擎**：{engine_line}",
                f"- **综合研判**：{LAMP_EMOJI.get(executive_conclusion.get('status', 'normal'), '')} **{executive_conclusion.get('stance', '')}**",
                f"- **主线总结**：{executive_conclusion.get('headline', '')}",
                f"- **{executive_conclusion.get('crisis_note', '')}**",
                "",
            ]
        )

    lines.extend(
        [
            "## 一、顶层跨市场晴雨表",
            "",
            "| 综合信号 | 当前读数 | 状态判断 | 关键构成摘要 |",
            "|---|---|---|---|",
        ]
    )
    for b in barometers:
        lines.append(
            f"| **{b['title']}** | `{b['value']}` | {LAMP_EMOJI.get(b['status'], '')} ({b['badge']}) | {b['subtext']} |"
        )

    # Active alerts
    lines.extend(["", "## 二、重点异常与阈值告警", ""])
    if not alerts:
        lines.append("- 当前无触发阈值告警，全部指标运行在常规区间。")
    else:
        for a in alerts:
            icon = "🔴" if a["severity"] == "critical" else ("🟡" if a["severity"] == "warning" else "🔵")
            lines.append(
                f"- {icon} **{a['title']}**（`{a['obs_date']}`）：{a['message']}"
            )

    # National team highlight
    nt = snapshots.get("ashare_national_team_signal") or {}
    nt_extra = nt.get("extra") or {}
    lines.extend(
        [
            "",
            "## 三、A股国家队宽基 ETF 组合信号速览",
            "",
            f"- **组合放量倍数**：`{nt.get('latest_value', '-')}x`（状态：**{nt_extra.get('regime', '常态')}**，最新日期 `{nt.get('latest_date', '-')}`）",
            f"- **7只核心宽基 ETF 合计成交额**：`{nt_extra.get('total_turnover_yi', '-')}` 亿元（20日均量 `{nt_extra.get('ma20_turnover_yi', '-')}` 亿元）",
        ]
    )
    top_etfs = nt_extra.get("top_etfs_yi") or {}
    if top_etfs:
        parts = "、".join(f"{k} {v}亿" for k, v in top_etfs.items())
        lines.append(f"- **主力成交分布**：{parts}")

    # Crisis escalation monitor
    lines.extend(
        [
            "",
            "## 四、AI硬件调整 → 全球经济危机传导检查表",
            "",
            f"- **当前情景判定**：**{crisis_monitor['scenario_title']}**",
            f"- **升级组合信号计数**：`{crisis_monitor['triggered_count']} / {crisis_monitor['total_conditions']}` 条满足",
            f"- **情景概率参考**：情景 A（行业调整）`{crisis_monitor['scenario_probs']['A']}%` ｜ 情景 B（2000式泡沫破裂）`{crisis_monitor['scenario_probs']['B']}%` ｜ 情景 C（信用危机传染）`{crisis_monitor['scenario_probs']['C']}%`",
            "",
            "### 4.1 升级组合条件实时核验",
            "",
        ]
    )
    for cond in crisis_monitor["conditions"]:
        mark = "[x] 🔴 已触发" if cond["triggered"] else "[ ] 🟢 未触发"
        lines.append(
            f"- {mark} **{cond['title']}** — 当前 `{cond['current_text']}`（阈值：{cond['threshold_text']}）"
        )

    lines.extend(
        [
            "",
            "### 4.2 六大核心危机追踪指标灯号",
            "",
            "| # | 指标 | 当前读数 | 🟢 正常 | 🟡 警惕 | 🔴 危险 | 状态 |",
            "|---|---|---|---|---|---|---|",
        ]
    )
    for row in crisis_monitor["core_rows"]:
        lines.append(
            f"| {row['num']} | {row['name']} | **{row['value_text']}** | {row['green']} | {row['yellow']} | {row['red']} | {LAMP_EMOJI.get(row['lamp'], '')} |"
        )

    # Full 4-dimension tables with per-sector conclusions
    lines.extend(["", "## 五、四大维度研判结论与全量指标明细", ""])
    for cat_id, meta in CATEGORY_META.items():
        lines.append(f"### {meta['name']}（{meta['subtitle']}）")
        lines.append("")
        sec = (section_conclusions or {}).get(cat_id)
        if sec:
            lines.append(
                f"> **板块结论（{LAMP_EMOJI.get(sec['status'], '')} · {sec['badge']}）**：{sec['headline']}"
            )
            lines.append("")
            for b in sec.get("bullets") or []:
                lines.append(f"- {b}")
            if sec.get("watchpoint"):
                lines.append(f"- **重点观察**：{sec['watchpoint']}")
            lines.append("")

        lines.extend(
            [
                "| 子模块 | 指标名称 | 最新值 | 较上期 | 历史分位 | 状态 | 日期 | 来源 |",
                "|---|---|---|---|---|---|---|---|",
            ]
        )
        for spec in INDICATORS:
            if spec.category != cat_id:
                continue
            s = snapshots.get(spec.code) or {}
            val_str = (
                f"{s['latest_value']:,.{spec.decimals}f} {spec.unit}"
                if s.get("latest_value") is not None
                else "-"
            )
            delta_str = (
                f"{s['delta']:+.{spec.decimals}f} ({s['delta_pct']:+.2f}%)"
                if s.get("delta") is not None
                else "-"
            )
            pct_str = f"{s['percentile']:.0f}%" if s.get("percentile") is not None else "-"
            lines.append(
                f"| {spec.sub_category} | {spec.name} | `{val_str}` | {delta_str} | {pct_str} | {LAMP_EMOJI.get(s.get('status', 'normal'), '')} | {s.get('latest_date', '-')} | {SOURCE_LABEL.get(s.get('source_status', 'seed'), '')} |"
            )
        lines.append("")

    return "\n".join(lines).strip() + "\n"
