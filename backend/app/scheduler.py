from __future__ import annotations

import asyncio
import logging
from typing import Any

from .collectors.ai_compute import (
    collect_ai_compute,
    load_snapshot_history,
    save_snapshot_history,
)
from .collectors.base import CollectorResult, HttpClient
from .collectors.composite import (
    build_indicator_snapshots,
    generate_alerts,
    recompute_cross_source_derived,
)
from .collectors.eastmoney import (
    collect_eastmoney,
    collect_eastmoney_us_bonds_fallback,
    collect_eastmoney_us_macro_fallback,
)
from .collectors.fred import collect_fred, collect_fred_vix_fallback
from .collectors.seed_data import build_seed_observations
from .collectors.yahoo import collect_yahoo, collect_yahoo_us10y_fallback
from .config import Settings
from .db import Database

logger = logging.getLogger("market_monitor.scheduler")


class RefreshOrchestrator:
    """Manages startup seeding, live multi-source collection, recomputation, and periodic scheduling."""

    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self.snapshot_archive_path = settings.database_path.parent / "snapshot_history.json"
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def bootstrap_sync(self) -> dict[str, Any]:
        """Ensure DB has baseline history + structured fundamentals + alerts on cold start."""
        if not self.db.has_observations():
            seed_records = build_seed_observations()
            self.db.upsert_observations(seed_records)
            archived_snaps = load_snapshot_history(self.snapshot_archive_path)
            if archived_snaps:
                self.db.upsert_observations(archived_snaps)

        # Always reconcile structured fundamentals JSON so edits/deletions in config/ai_fundamentals.json take effect
        client = HttpClient(timeout_seconds=self.settings.http_timeout_seconds)
        ai_res = collect_ai_compute(
            client, self.settings.fundamentals_path, enable_live=False
        )
        if ai_res.records or ai_res.structured_indicators:
            self.db.upsert_observations(
                ai_res.records,
                sync_structured_codes=set(ai_res.structured_indicators),
            )

        recompute_cross_source_derived(self.db)
        snapshots = build_indicator_snapshots(self.db)
        alerts = generate_alerts(snapshots)
        self.db.replace_alerts(alerts)

        # Record initial bootstrap run if table is empty
        if not self.db.get_fetch_runs(limit=1):
            run_id = self.db.create_fetch_run("startup", "all")
            self.db.finish_fetch_run(
                run_id=run_id,
                status="completed",
                live_count=0,
                structured_count=len(ai_res.structured_indicators),
                fallback_count=len(snapshots) - len(ai_res.structured_indicators),
                alerts_count=len(alerts),
                details={
                    "mode": "bootstrap_baseline",
                    "structured_indicators": ai_res.structured_indicators,
                },
            )
        return {"alerts_count": len(alerts), "indicators_count": len(snapshots)}

    def _run_collection_sync(
        self, scope: str = "all", allow_live: bool = True
    ) -> dict[str, Any]:
        client = HttpClient(timeout_seconds=self.settings.http_timeout_seconds)
        results: list[CollectorResult] = []

        # Always refresh and reconcile structured fundamentals first
        ai_res = collect_ai_compute(
            client,
            self.settings.fundamentals_path,
            enable_live=allow_live and scope in {"all", "ai_compute"},
        )
        results.append(ai_res)

        if allow_live:
            if scope in {"all", "macro", "markets"}:
                results.append(collect_fred(client))
            if scope in {"all", "markets", "ai_compute"}:
                results.append(collect_yahoo(client))
            if scope in {"all", "ashare", "ai_compute", "macro", "markets"}:
                results.append(collect_eastmoney(client))

        live_codes: set[str] = set()
        structured_codes: set[str] = set()
        errors: dict[str, dict[str, str]] = {}

        for res in results:
            sync_codes = set(res.structured_indicators) if res.source_group == "ai_compute" else None
            if res.records or sync_codes:
                self.db.upsert_observations(res.records, sync_structured_codes=sync_codes)
            live_codes.update(res.live_indicators)
            structured_codes.update(res.structured_indicators)
            if res.errors:
                errors[res.source_group] = res.errors

        # Cross-source fallbacks when primary sources fail
        if allow_live and scope in {"all", "macro", "markets"}:
            missing_us_bonds = {"us_10y_yield", "us_10y_2y_spread"} - live_codes
            if missing_us_bonds:
                fb_bonds = collect_eastmoney_us_bonds_fallback(client, missing_us_bonds)
                if fb_bonds.records:
                    self.db.upsert_observations(fb_bonds.records)
                    live_codes.update(fb_bonds.live_indicators)
                    if "fred" in errors:
                        for code in fb_bonds.live_indicators:
                            errors["fred"].pop(code, None)
                elif fb_bonds.errors:
                    errors[fb_bonds.source_group] = fb_bonds.errors

            if "us_10y_yield" not in live_codes:
                fb_us10 = collect_yahoo_us10y_fallback(client)
                if fb_us10.records:
                    self.db.upsert_observations(fb_us10.records)
                    live_codes.update(fb_us10.live_indicators)
                    if "fred" in errors:
                        errors["fred"].pop("us_10y_yield", None)
                elif fb_us10.errors:
                    errors[fb_us10.source_group] = fb_us10.errors

            missing_us_macro = {"us_cpi_yoy", "us_unrate", "us_sahm_rule"} - live_codes
            if missing_us_macro:
                fb_macro = collect_eastmoney_us_macro_fallback(client, missing_us_macro)
                if fb_macro.records:
                    self.db.upsert_observations(fb_macro.records)
                    live_codes.update(fb_macro.live_indicators)
                    if "fred" in errors:
                        for code in fb_macro.live_indicators:
                            errors["fred"].pop(code, None)
                if fb_macro.errors:
                    errors[fb_macro.source_group] = fb_macro.errors

        if allow_live and scope in {"all", "markets"}:
            if "vix" not in live_codes:
                fb_vix = collect_fred_vix_fallback(client)
                if fb_vix.records:
                    self.db.upsert_observations(fb_vix.records)
                    live_codes.update(fb_vix.live_indicators)
                    if "yahoo" in errors:
                        errors["yahoo"].pop("vix", None)
                elif fb_vix.errors:
                    errors[fb_vix.source_group] = fb_vix.errors

        # Clean empty error groups after fallbacks recover failed primary indicators
        errors = {k: v for k, v in errors.items() if v}

        recompute_cross_source_derived(self.db)
        save_snapshot_history(self.db.get_all_series_map(), self.snapshot_archive_path)
        snapshots = build_indicator_snapshots(self.db)
        if allow_live:
            snap_by_code = {s["code"]: s for s in snapshots}
            if (
                "cn_10y_yield" in live_codes
                and "csi300_pe_ttm" in live_codes
                and (snap_by_code.get("ashare_erp") or {}).get("source_status") == "live"
            ):
                live_codes.add("ashare_erp")
            if (
                "cn_10y_yield" in live_codes
                and "us_10y_yield" in live_codes
                and (snap_by_code.get("cn_us_10y_spread") or {}).get("source_status") == "live"
            ):
                live_codes.add("cn_us_10y_spread")

        alerts = generate_alerts(snapshots)
        self.db.replace_alerts(alerts)

        total_indicators = len(snapshots)
        covered = len(live_codes | structured_codes)
        fallback_count = max(0, total_indicators - covered)

        if allow_live and not live_codes and errors:
            status = "degraded_cached"
        elif errors:
            status = "partial_live"
        else:
            status = "completed"

        return {
            "status": status,
            "live_count": len(live_codes),
            "structured_count": len(structured_codes),
            "fallback_count": fallback_count,
            "alerts_count": len(alerts),
            "details": {
                "live_indicators": sorted(live_codes),
                "structured_indicators": sorted(structured_codes),
                "error_groups": {k: len(v) for k, v in errors.items()},
                "sample_errors": {
                    k: next(iter(v.values())) for k, v in errors.items() if v
                },
            },
        }

    async def trigger_refresh(
        self,
        trigger_type: str = "manual",
        scope: str = "all",
        allow_live: bool | None = None,
    ) -> dict[str, Any]:
        if self._lock.locked():
            return {
                "skipped": True,
                "message": "已有采集任务正在执行中，请稍候查看运行日志。",
            }
        effective_live = (
            self.settings.enable_live_fetch if allow_live is None else allow_live
        )
        async with self._lock:
            run_id = self.db.create_fetch_run(trigger_type, scope)
            try:
                outcome = await asyncio.to_thread(
                    self._run_collection_sync, scope, effective_live
                )
                self.db.finish_fetch_run(
                    run_id=run_id,
                    status=outcome["status"],
                    live_count=outcome["live_count"],
                    structured_count=outcome["structured_count"],
                    fallback_count=outcome["fallback_count"],
                    alerts_count=outcome["alerts_count"],
                    details=outcome["details"],
                )
                return {"run_id": run_id, "skipped": False, **outcome}
            except Exception as exc:
                logger.exception("Refresh run %s failed", run_id)
                self.db.finish_fetch_run(
                    run_id=run_id,
                    status="failed",
                    live_count=0,
                    structured_count=0,
                    fallback_count=0,
                    alerts_count=0,
                    details={"error": str(exc)},
                )
                raise

    async def _loop(self) -> None:
        interval_sec = self.settings.refresh_interval_minutes * 60
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_sec)
            except asyncio.TimeoutError:
                try:
                    await self.trigger_refresh(trigger_type="scheduled", scope="all")
                except Exception:
                    logger.exception("Scheduled refresh failed")

    def start_background_loop(self) -> None:
        if not self.settings.enable_scheduler or self._task is not None:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop(), name="market-monitor-scheduler")

    async def stop_background_loop(self) -> None:
        if self._task is None:
            return
        self._stop_event.set()
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
