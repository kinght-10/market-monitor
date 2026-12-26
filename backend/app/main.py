from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .collectors.composite import (
    apply_ai_analysis_override,
    build_barometers,
    build_category_summaries,
    build_crisis_monitor,
    build_executive_conclusion,
    build_indicator_snapshots,
    build_section_conclusions,
)
from .config import Settings, load_settings
from .db import Database
from .metrics_catalog import CATEGORY_META, INDICATOR_MAP, INDICATORS
from .reporting import build_csv_report, build_json_report, build_markdown_report
from .scheduler import RefreshOrchestrator


class RefreshRequest(BaseModel):
    scope: str = "all"  # all | macro | markets | ashare | ai_compute
    allow_live: bool | None = None


def create_app(custom_settings: Settings | None = None) -> FastAPI:
    cfg = custom_settings or load_settings()
    db = Database(cfg.database_path)
    orchestrator = RefreshOrchestrator(db=db, settings=cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        orchestrator.bootstrap_sync()
        orchestrator.start_background_loop()
        yield
        await orchestrator.stop_background_loop()

    app = FastAPI(
        title=cfg.app_name,
        version="1.0.0",
        description="宏观经济、金融市场、A股股市、AI算力与经济危机传导自动化指标监控系统",
        lifespan=lifespan,
    )
    app.state.db = db
    app.state.settings = cfg
    app.state.orchestrator = orchestrator

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        runs = db.get_fetch_runs(limit=1)
        return {
            "status": "ok",
            "app_name": cfg.app_name,
            "indicator_count": len(INDICATORS),
            "refresh_interval_minutes": cfg.refresh_interval_minutes,
            "live_fetch_enabled": cfg.enable_live_fetch,
            "last_run": runs[0] if runs else None,
            "server_time_utc": datetime.now(timezone.utc).isoformat(),
        }

    @app.get("/api/overview")
    def overview() -> dict[str, Any]:
        snapshots = build_indicator_snapshots(db)
        crisis = build_crisis_monitor(snapshots)
        barometers = build_barometers(snapshots, crisis)
        categories = build_category_summaries(snapshots)
        section_conclusions = build_section_conclusions(snapshots, crisis)
        executive_conclusion = build_executive_conclusion(
            snapshots, crisis, section_conclusions
        )
        section_conclusions, executive_conclusion = apply_ai_analysis_override(
            section_conclusions, executive_conclusion, cfg.analysis_path
        )
        alerts = db.get_alerts()
        runs = db.get_fetch_runs(limit=5)
        source_breakdown = {
            "live": sum(1 for s in snapshots.values() if s["source_status"] == "live"),
            "structured": sum(1 for s in snapshots.values() if s["source_status"] == "structured"),
            "seed": sum(1 for s in snapshots.values() if s["source_status"] == "seed"),
        }
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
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
            "refresh_interval_minutes": cfg.refresh_interval_minutes,
        }

    @app.get("/api/crisis-monitor")
    def crisis_monitor() -> dict[str, Any]:
        snapshots = build_indicator_snapshots(db)
        return build_crisis_monitor(snapshots)

    @app.get("/api/indicators")
    def list_indicators(
        category: str | None = Query(default=None),
        q: str | None = Query(default=None),
        alerts_only: bool = Query(default=False),
        crisis_only: bool = Query(default=False),
    ) -> dict[str, Any]:
        snapshots = build_indicator_snapshots(db)
        items = [snapshots[spec.code] for spec in INDICATORS]
        if category and category != "all":
            items = [i for i in items if i["category"] == category]
        if alerts_only:
            items = [i for i in items if i["status"] in {"warning", "critical"}]
        if crisis_only:
            items = [i for i in items if i["is_crisis_core"] or i["crisis_layer"]]
        if q:
            kw = q.strip().lower()
            items = [
                i
                for i in items
                if kw in i["name"].lower()
                or kw in i["code"].lower()
                or kw in i["sub_category"].lower()
                or kw in i["description"].lower()
            ]
        return {
            "total": len(items),
            "categories": list(CATEGORY_META.values()),
            "items": items,
        }

    @app.get("/api/indicators/{code}/history")
    def indicator_history(
        code: str,
        range_key: str = Query(default="6m", alias="range"),
    ) -> dict[str, Any]:
        spec = INDICATOR_MAP.get(code)
        if not spec:
            raise HTTPException(status_code=404, detail=f"Indicator '{code}' not found")
        snapshots = build_indicator_snapshots(db)
        series = db.get_series(code, range_key=range_key)
        values = [p["value"] for p in series]
        stats = {
            "min": round(min(values), spec.decimals) if values else None,
            "max": round(max(values), spec.decimals) if values else None,
            "avg": round(sum(values) / len(values), spec.decimals) if values else None,
            "count": len(values),
        }
        return {
            "indicator": snapshots[code],
            "range": range_key,
            "stats": stats,
            "points": series,
        }

    @app.get("/api/alerts")
    def list_alerts() -> dict[str, Any]:
        alerts = db.get_alerts()
        return {"total": len(alerts), "items": alerts}

    @app.post("/api/jobs/refresh")
    async def trigger_refresh(body: RefreshRequest | None = None) -> dict[str, Any]:
        req = body or RefreshRequest()
        valid_scopes = {"all", "macro", "markets", "ashare", "ai_compute"}
        if req.scope not in valid_scopes:
            raise HTTPException(status_code=400, detail=f"Invalid scope '{req.scope}'")
        return await orchestrator.trigger_refresh(
            trigger_type="manual",
            scope=req.scope,
            allow_live=req.allow_live,
        )

    @app.get("/api/jobs/runs")
    def list_runs(limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
        runs = db.get_fetch_runs(limit=limit)
        return {"total": len(runs), "items": runs}

    @app.get("/api/export/{fmt}")
    def export_report(
        fmt: str,
        download: bool = Query(default=True),
    ) -> Response:
        snapshots = build_indicator_snapshots(db)
        crisis = build_crisis_monitor(snapshots)
        barometers = build_barometers(snapshots, crisis)
        section_conclusions = build_section_conclusions(snapshots, crisis)
        executive_conclusion = build_executive_conclusion(
            snapshots, crisis, section_conclusions
        )
        section_conclusions, executive_conclusion = apply_ai_analysis_override(
            section_conclusions, executive_conclusion, cfg.analysis_path
        )
        alerts = db.get_alerts()
        runs = db.get_fetch_runs(limit=5)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d")

        if fmt == "csv":
            content = build_csv_report(snapshots)
            headers = (
                {"Content-Disposition": f'attachment; filename="market_monitor_{stamp}.csv"'}
                if download
                else {}
            )
            return Response(content=content, media_type="text/csv; charset=utf-8", headers=headers)
        if fmt == "json":
            content = build_json_report(
                barometers,
                crisis,
                snapshots,
                alerts,
                runs,
                executive_conclusion=executive_conclusion,
                section_conclusions=section_conclusions,
            )
            headers = (
                {"Content-Disposition": f'attachment; filename="market_monitor_{stamp}.json"'}
                if download
                else {}
            )
            return Response(
                content=content, media_type="application/json; charset=utf-8", headers=headers
            )
        if fmt in {"md", "markdown"}:
            content = build_markdown_report(
                barometers,
                crisis,
                snapshots,
                alerts,
                executive_conclusion=executive_conclusion,
                section_conclusions=section_conclusions,
            )
            headers = (
                {"Content-Disposition": f'attachment; filename="market_daily_report_{stamp}.md"'}
                if download
                else {}
            )
            return PlainTextResponse(
                content=content, media_type="text/markdown; charset=utf-8", headers=headers
            )
        raise HTTPException(status_code=400, detail="Unsupported format; use csv, json, or markdown")

    # Mount static frontend at root after API routes so /api/* takes precedence
    if cfg.frontend_dir.exists():
        app.mount("/", StaticFiles(directory=str(cfg.frontend_dir), html=True), name="frontend")

    return app


app = create_app()
