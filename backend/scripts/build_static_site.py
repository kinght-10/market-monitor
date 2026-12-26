from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.collectors.composite import (
    apply_ai_analysis_override,
    build_barometers,
    build_category_summaries,
    build_crisis_monitor,
    build_executive_conclusion,
    build_indicator_snapshots,
    build_section_conclusions,
)
from backend.app.config import Settings, load_settings
from backend.app.db import Database
from backend.app.metrics_catalog import CATEGORY_META, INDICATORS
from backend.app.reporting import (
    build_csv_report,
    build_json_report,
    build_markdown_report,
)
from backend.app.scheduler import RefreshOrchestrator


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def build_static_site(
    output_dir: Path,
    cfg: Settings | None = None,
    allow_live: bool = True,
    trigger_type: str = "github_actions",
) -> dict[str, Any]:
    """Fetch/refresh all 44 indicators into SQLite and export a zero-backend static site."""
    settings = cfg or load_settings()
    db = Database(settings.database_path)
    orchestrator = RefreshOrchestrator(db=db, settings=settings)

    orchestrator.bootstrap_sync()
    refresh_outcome = asyncio.run(
        orchestrator.trigger_refresh(
            trigger_type=trigger_type,
            scope="all",
            allow_live=allow_live,
        )
    )

    snapshots = build_indicator_snapshots(db)
    crisis = build_crisis_monitor(snapshots)
    barometers = build_barometers(snapshots, crisis)
    categories = build_category_summaries(snapshots)
    section_conclusions = build_section_conclusions(snapshots, crisis)
    executive_conclusion = build_executive_conclusion(
        snapshots, crisis, section_conclusions
    )
    section_conclusions, executive_conclusion = apply_ai_analysis_override(
        section_conclusions, executive_conclusion, settings.analysis_path
    )
    alerts = db.get_alerts()
    runs = db.get_fetch_runs(limit=25)
    now_iso = datetime.now(timezone.utc).isoformat()

    if output_dir.exists():
        shutil.rmtree(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Copy frontend assets
    for item in settings.frontend_dir.iterdir():
        dest = output_dir / item.name
        if item.is_dir():
            shutil.copytree(item, dest)
        else:
            shutil.copy2(item, dest)

    # 2. Inject static mode flag into dist/index.html
    index_path = output_dir / "index.html"
    html = index_path.read_text(encoding="utf-8")
    static_snippet = (
        f'<script>window.__MP_STATIC__ = true; window.__MP_BUILT_AT__ = "{now_iso}";</script>\n'
        '  <script type="module" src="./js/app.js"></script>'
    )
    if '<script type="module" src="./js/app.js"></script>' in html:
        html = html.replace('<script type="module" src="./js/app.js"></script>', static_snippet)
    elif '<script type="module" src="/js/app.js"></script>' in html:
        html = html.replace('<script type="module" src="/js/app.js"></script>', static_snippet)
    index_path.write_text(html, encoding="utf-8")

    # 3. Write .nojekyll for GitHub Pages
    (output_dir / ".nojekyll").write_text("", encoding="utf-8")

    # 4. Write JSON snapshots
    data_dir = output_dir / "data"
    source_breakdown = {
        "live": sum(1 for s in snapshots.values() if s["source_status"] == "live"),
        "structured": sum(1 for s in snapshots.values() if s["source_status"] == "structured"),
        "seed": sum(1 for s in snapshots.values() if s["source_status"] == "seed"),
    }

    overview_payload = {
        "generated_at": now_iso,
        "indicator_count": len(INDICATORS),
        "barometers": barometers,
        "executive_conclusion": executive_conclusion,
        "section_conclusions": section_conclusions,
        "categories": categories,
        "crisis_monitor": crisis,
        "alerts_summary": {
            "total": len(alerts),
            "critical": sum(1 for a in alerts if a["severity"] == "critical"),
            "warning": sum(1 for a in alerts if a["severity"] == "warning"),
            "info": sum(1 for a in alerts if a["severity"] == "info"),
        },
        "source_breakdown": source_breakdown,
        "last_run": runs[0] if runs else None,
        "refresh_interval_minutes": settings.refresh_interval_minutes,
        "deployment_mode": "static_pages",
    }
    _write_json(data_dir / "overview.json", overview_payload)
    _write_json(
        data_dir / "indicators.json",
        {
            "total": len(INDICATORS),
            "categories": list(CATEGORY_META.values()),
            "items": [snapshots[spec.code] for spec in INDICATORS],
        },
    )
    _write_json(data_dir / "crisis-monitor.json", crisis)
    _write_json(data_dir / "alerts.json", {"total": len(alerts), "items": alerts})
    _write_json(data_dir / "runs.json", {"total": len(runs), "items": runs})

    # 5. Per-indicator full history files (client slices 1m/3m/6m/1y/all)
    hist_dir = data_dir / "history"
    for spec in INDICATORS:
        points = db.get_series(spec.code, range_key="all")
        _write_json(
            hist_dir / f"{spec.code}.json",
            {
                "indicator": snapshots[spec.code],
                "points": points,
            },
        )

    # 6. Pre-built report exports (CSV / JSON / Markdown)
    exports_dir = data_dir / "exports"
    exports_dir.mkdir(parents=True, exist_ok=True)
    (exports_dir / "market_monitor.csv").write_text(
        build_csv_report(snapshots), encoding="utf-8"
    )
    (exports_dir / "market_monitor.json").write_text(
        build_json_report(
            barometers,
            crisis,
            snapshots,
            alerts,
            runs,
            executive_conclusion=executive_conclusion,
            section_conclusions=section_conclusions,
        ),
        encoding="utf-8",
    )
    (exports_dir / "market_daily_report.md").write_text(
        build_markdown_report(
            barometers,
            crisis,
            snapshots,
            alerts,
            executive_conclusion=executive_conclusion,
            section_conclusions=section_conclusions,
        ),
        encoding="utf-8",
    )

    return {
        "output_dir": str(output_dir),
        "built_at": now_iso,
        "indicator_count": len(INDICATORS),
        "refresh": refresh_outcome,
        "source_breakdown": source_breakdown,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Fetch MarketPulse indicators and build a zero-backend static site."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "dist",
        help="Target output directory for the static site (default: ./dist)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Skip live network fetching and build from SQLite + structured fundamentals only",
    )
    parser.add_argument(
        "--trigger",
        default="github_actions",
        help="Trigger type recorded in fetch_runs (default: github_actions)",
    )
    args = parser.parse_args()
    summary = build_static_site(
        output_dir=args.output,
        allow_live=not args.offline,
        trigger_type=args.trigger,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
