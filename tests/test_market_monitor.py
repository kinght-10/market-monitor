from __future__ import annotations

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import urlencode

import urllib3
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.app.collectors.composite import (
    build_crisis_monitor,
    build_indicator_snapshots,
    generate_alerts,
)
from backend.app.collectors.eastmoney import compute_national_team_series
from backend.app.config import Settings
from backend.app.db import Database
from backend.app.main import create_app
from backend.app.metrics_catalog import INDICATORS


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class MarketMonitorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_monitor.db"
        self.port = _free_port()
        self.cfg = Settings(
            app_name="Test MarketPulse",
            app_host="127.0.0.1",
            app_port=self.port,
            database_path=self.db_path,
            fundamentals_path=ROOT / "config" / "ai_fundamentals.json",
            frontend_dir=ROOT / "frontend",
            refresh_interval_minutes=60,
            enable_live_fetch=False,  # deterministic offline test mode
            http_timeout_seconds=1.5,
            enable_scheduler=False,
        )
        self.app = create_app(self.cfg)
        uv_cfg = uvicorn.Config(
            self.app, host="127.0.0.1", port=self.port, log_level="error"
        )
        self.server = uvicorn.Server(uv_cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()

        self.http = urllib3.PoolManager()
        self.base_url = f"http://127.0.0.1:{self.port}"
        for _ in range(50):
            try:
                r = self.http.request("GET", f"{self.base_url}/api/health")
                if r.status == 200:
                    break
            except Exception:
                time.sleep(0.05)

    def tearDown(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)
        self.tmp.cleanup()

    def _get(self, path: str, params: dict | None = None):
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        return self.http.request("GET", url)

    def _post_json(self, path: str, payload: dict):
        return self.http.request(
            "POST",
            f"{self.base_url}{path}",
            body=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )

    def test_catalog_has_all_44_indicators(self) -> None:
        self.assertEqual(len(INDICATORS), 44)
        codes = {s.code for s in INDICATORS}
        for required in (
            "brent_crude",
            "ashare_national_team_signal",
            "neocloud_cds_spread",
            "us_hy_oas",
            "gpu_h100_hourly",
            "kbw_spx_rel_1m",
            "kr_tw_chip_export_yoy",
            "us_initial_claims",
            "us_sahm_rule",
            "us_nfci",
            "private_credit_bdc",
        ):
            self.assertIn(required, codes)
        sub_counts: dict[tuple[str, str], int] = {}
        for spec in INDICATORS:
            key = (spec.category, spec.sub_category)
            sub_counts[key] = sub_counts.get(key, 0) + 1
        for (cat, sub), cnt in sub_counts.items():
            self.assertGreaterEqual(cnt, 2, f"Sub-category {cat}/{sub} has only {cnt} indicator")

    def test_overview_and_crisis_escalation_matrix(self) -> None:
        resp = self._get("/api/overview")
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.data.decode("utf-8"))
        self.assertEqual(data["indicator_count"], 44)
        self.assertEqual(len(data["barometers"]), 5)
        crisis = data["crisis_monitor"]
        self.assertEqual(crisis["total_conditions"], 4)
        self.assertEqual(len(crisis["core_rows"]), 7)  # 1..5, 6a, 6b
        # Baseline has CoreWeave CDS > 1000bp triggered (1/4 -> Scenario A)
        self.assertEqual(crisis["triggered_count"], 1)
        self.assertEqual(crisis["scenario"], "A")

    def test_crisis_escalation_upgrades_to_scenario_c(self) -> None:
        db: Database = self.app.state.db
        db.upsert_observations(
            [
                {"indicator_code": "us_hy_oas", "obs_date": "2027-01-15", "value": 520.0, "source_status": "live"},
                {"indicator_code": "gpu_h100_hourly", "obs_date": "2027-01-15", "value": 1.45, "source_status": "live"},
                {"indicator_code": "kbw_spx_rel_1m", "obs_date": "2027-01-15", "value": -8.2, "source_status": "live"},
            ]
        )
        snaps = build_indicator_snapshots(db)
        crisis = build_crisis_monitor(snaps)
        self.assertEqual(crisis["triggered_count"], 4)
        self.assertEqual(crisis["scenario"], "C")
        alerts = generate_alerts(snaps)
        alert_codes = {a["indicator_code"] for a in alerts}
        self.assertIn("neocloud_cds_spread", alert_codes)
        self.assertIn("gpu_h100_hourly", alert_codes)

    def test_national_team_etf_composite_signal_calculation(self) -> None:
        etf_names = ["华泰柏瑞沪深300ETF", "易方达沪深300ETF", "华夏上证50ETF", "南方中证500ETF"]
        etf_klines: dict[str, list[dict]] = {name: [] for name in etf_names}
        csi300_by_date: dict[str, dict] = {}
        for day in range(1, 26):
            dt = f"2026-11-{day:02d}"
            mult = 2.2 if day == 25 else 1.0
            csi300_by_date[dt] = {"date": dt, "close": 4000.0, "pct_chg": -1.1 if day == 25 else 0.1}
            for name in etf_names:
                etf_klines[name].append(
                    {"date": dt, "close": 4.0, "amount": 50e8 * mult, "pct_chg": -0.8 if day == 25 else 0.1}
                )
        records = compute_national_team_series(etf_klines, csi300_by_date)
        self.assertGreaterEqual(len(records), 5)
        latest = records[-1]
        self.assertEqual(latest["obs_date"], "2026-11-25")
        # 2.2x * 1.12 down-day weighting = 2.46x
        self.assertAlmostEqual(latest["value"], 2.46, places=2)
        self.assertEqual(latest["extra"]["regime"], "疑似强力护盘托底")

    def test_csindex_pe_and_market_breadth_parsers(self) -> None:
        from backend.app.collectors.eastmoney import (
            parse_csindex_pe_payload,
            parse_market_breadth_payload,
        )

        pe_payload = {
            "code": "200",
            "data": [
                {"tradeDate": "20261223", "peg": "12.84"},
                {"tradeDate": "2026-12-24", "peg": 12.91},
                {"tradeDate": "20261225", "peg": "-"},
            ],
        }
        pts = parse_csindex_pe_payload(pe_payload)
        self.assertEqual(pts, [("2026-12-23", 12.84), ("2026-12-24", 12.91)])
        self.assertEqual(parse_csindex_pe_payload({"code": "500", "data": pe_payload["data"]}), [])

        breadth_payload = {
            "data": {
                "diff": [
                    {"f12": "000001", "f104": 1500, "f105": 700, "f106": 100},
                    {"f12": "399001", "f104": 1800, "f105": 1100, "f106": 100},
                ]
            }
        }
        breadth = parse_market_breadth_payload(breadth_payload)
        self.assertIsNotNone(breadth)
        self.assertEqual(breadth["up_count"], 3300)
        self.assertEqual(breadth["total_count"], 5300)
        self.assertAlmostEqual(breadth["up_ratio"], round(3300 / 5300 * 100, 1), places=1)

    def test_equal_weight_fixed_anchor_prevents_rolling_drift(self) -> None:
        from backend.app.collectors.eastmoney import _build_equal_weight_from_klines
        from backend.app.collectors.yahoo import _build_equal_weight_index

        dates_full = [f"2025-05-{d:02d}" for d in range(10, 31)] + [
            f"2025-06-{d:02d}" for d in range(2, 25)
        ]
        dates_trimmed = dates_full[10:]  # simulates rolling window shifting forward

        s1_full = {dt: 100.0 + i * 1.5 for i, dt in enumerate(dates_full)}
        s2_full = {dt: 50.0 + i * 0.8 for i, dt in enumerate(dates_full)}
        s1_trim = {dt: s1_full[dt] for dt in dates_trimmed}
        s2_trim = {dt: s2_full[dt] for dt in dates_trimmed}

        idx_full, base_full = _build_equal_weight_index([s1_full, s2_full], anchor_date="2025-06-02")
        idx_trim, base_trim = _build_equal_weight_index([s1_trim, s2_trim], anchor_date="2025-06-02")
        self.assertEqual(base_full, "2025-06-02")
        self.assertEqual(base_trim, "2025-06-02")
        self.assertEqual(idx_full[-1], idx_trim[-1])

        k_full = {
            "a": [{"date": dt, "close": s1_full[dt]} for dt in dates_full],
            "b": [{"date": dt, "close": s2_full[dt]} for dt in dates_full],
        }
        k_trim = {
            "a": [{"date": dt, "close": s1_trim[dt]} for dt in dates_trimmed],
            "b": [{"date": dt, "close": s2_trim[dt]} for dt in dates_trimmed],
        }
        em_full, em_base_full = _build_equal_weight_from_klines(k_full, anchor_date="2025-06-02")
        em_trim, em_base_trim = _build_equal_weight_from_klines(k_trim, anchor_date="2025-06-02")
        self.assertEqual(em_base_full, "2025-06-02")
        self.assertEqual(em_base_trim, "2025-06-02")
        self.assertEqual(em_full[-1], em_trim[-1])

    def test_cross_source_erp_status_and_holiday_lag_alignment(self) -> None:
        from backend.app.collectors.composite import recompute_cross_source_derived

        isolated_db = Database(Path(self.tmp.name) / "erp_test.db")
        # 1. Live CN10Y + Seed PE must NOT falsely mark ERP as live
        isolated_db.upsert_observations(
            [
                {"indicator_code": "cn_10y_yield", "obs_date": "2026-12-20", "value": 1.75, "source_status": "live"},
                {"indicator_code": "csi300_pe_ttm", "obs_date": "2026-12-20", "value": 12.5, "source_status": "seed"},
            ]
        )
        recompute_cross_source_derived(isolated_db)
        erp_pts = isolated_db.get_series("ashare_erp")
        self.assertEqual(len(erp_pts), 1)
        self.assertEqual(erp_pts[-1]["source_status"], "seed")

        # 2. Live PE (T-1 lag) + Live CN10Y aligns within 5-day window and marks ERP live
        isolated_db.upsert_observations(
            [
                {"indicator_code": "cn_10y_yield", "obs_date": "2026-12-24", "value": 1.72, "source_status": "live"},
                {"indicator_code": "csi300_pe_ttm", "obs_date": "2026-12-23", "value": 12.5, "source_status": "live"},
            ]
        )
        recompute_cross_source_derived(isolated_db)
        erp_pts = isolated_db.get_series("ashare_erp")
        self.assertEqual(erp_pts[-1]["date"], "2026-12-24")
        self.assertEqual(erp_pts[-1]["source_status"], "live")
        self.assertAlmostEqual(erp_pts[-1]["value"], round(100.0 / 12.5 - 1.72, 2), places=2)

    def test_structured_json_reconciliation_and_snapshot_archive(self) -> None:
        from backend.app.collectors.ai_compute import (
            load_snapshot_history,
            save_snapshot_history,
            select_flagship_completion_prices,
        )

        isolated_db = Database(Path(self.tmp.name) / "sync_test.db")
        # Seed + initial structured rows
        isolated_db.upsert_observations(
            [
                {"indicator_code": "cn_tsf_yoy", "obs_date": "2026-10-28", "value": 8.6, "source_status": "seed"},
                {"indicator_code": "cn_tsf_yoy", "obs_date": "2026-10-31", "value": 7.2, "source_status": "structured"},
                {"indicator_code": "cn_tsf_yoy", "obs_date": "2026-11-30", "value": 7.0, "source_status": "structured"},
            ],
            sync_structured_codes={"cn_tsf_yoy"},
        )
        # Reconcile after removing 2026-10-31 from JSON
        isolated_db.upsert_observations(
            [
                {"indicator_code": "cn_tsf_yoy", "obs_date": "2026-11-30", "value": 7.1, "source_status": "structured"},
            ],
            sync_structured_codes={"cn_tsf_yoy"},
        )
        pts = isolated_db.get_series("cn_tsf_yoy")
        self.assertEqual([(p["date"], p["value"]) for p in pts], [("2026-11-30", 7.1)])

        # Snapshot archive round-trip for single-point daily live series
        isolated_db.upsert_observations(
            [
                {"indicator_code": "llm_token_cost_idx", "obs_date": "2026-12-24", "value": 5.8, "source_status": "live"},
                {"indicator_code": "ashare_up_ratio", "obs_date": "2026-12-24", "value": 64.2, "source_status": "live"},
            ]
        )
        archive_path = Path(self.tmp.name) / "snapshot_history.json"
        save_snapshot_history(isolated_db.get_all_series_map(), archive_path)
        restored = load_snapshot_history(archive_path)
        self.assertEqual(len(restored), 2)
        self.assertEqual({r["indicator_code"] for r in restored}, {"llm_token_cost_idx", "ashare_up_ratio"})

        # Flagship LLM selector excludes mini/flash/free variants
        models = [
            {"id": "openai/gpt-4o", "pricing": {"completion": "0.00001"}},
            {"id": "openai/gpt-4o-mini", "pricing": {"completion": "0.0000006"}},
            {"id": "anthropic/claude-sonnet-4", "pricing": {"completion": "0.000015"}},
            {"id": "deepseek/deepseek-r1:free", "pricing": {"completion": "0"}},
            {"id": "google/gemini-2.5-pro", "pricing": {"completion": "0.00001"}},
        ]
        prices, sampled = select_flagship_completion_prices(models)
        self.assertEqual(len(prices), 3)
        self.assertNotIn("openai/gpt-4o-mini", sampled)
        self.assertNotIn("deepseek/deepseek-r1:free", sampled)

    def test_dual_source_fallbacks_and_dynamic_capex_labels(self) -> None:
        from backend.app.collectors.composite import _format_quarter_label, _next_year_label
        from backend.app.collectors.fred import collect_fred_vix_fallback
        from backend.app.collectors.yahoo import collect_yahoo_us10y_fallback

        class _FakeClient:
            def get_text(self, url: str, headers=None) -> str:
                return "DATE,VIXCLS\n2026-12-23,18.4\n2026-12-24,19.1\n"

            def get_json(self, url: str, headers=None) -> dict:
                return {
                    "chart": {
                        "result": [
                            {
                                "timestamp": [1798070400, 1798156800],
                                "indicators": {"quote": [{"close": [42.5, 43.1]}]},
                            }
                        ]
                    }
                }

        fake = _FakeClient()
        fb_vix = collect_fred_vix_fallback(fake)  # type: ignore[arg-type]
        self.assertIn("vix", fb_vix.live_indicators)
        self.assertEqual(fb_vix.records[-1]["value"], 19.1)

        fb_us10 = collect_yahoo_us10y_fallback(fake)  # type: ignore[arg-type]
        self.assertIn("us_10y_yield", fb_us10.live_indicators)
        self.assertAlmostEqual(fb_us10.records[-1]["value"], 4.31, places=2)

        self.assertEqual(_format_quarter_label("2026-12-31"), "2026Q4")
        self.assertEqual(_next_year_label("2026-12-31"), "2027 年")

    def test_cboe_vix_em_treasury_margin_and_sahm_fallbacks(self) -> None:
        from backend.app.collectors.eastmoney import (
            collect_eastmoney_us_bonds_fallback,
            collect_eastmoney_us_macro_fallback,
            compute_sahm_from_unrate,
            normalize_margin_trillion,
            parse_em_treasury_rows,
        )
        from backend.app.collectors.yahoo import parse_cboe_vix_csv

        # 1. Cboe official VIX CSV parsing (MM/DD/YYYY -> YYYY-MM-DD)
        vix_csv = (
            "DATE,OPEN,HIGH,LOW,CLOSE\n"
            "01/02/2024,13.2,14.0,13.0,13.5\n"
            "12/23/2026,18.1,19.0,17.9,18.42\n"
            "12/24/2026,18.4,18.9,18.0,18.75\n"
        )
        parsed_vix = parse_cboe_vix_csv(vix_csv, min_date="2024-06-01")
        self.assertNotIn("2024-01-02", parsed_vix)
        self.assertEqual(parsed_vix["2026-12-23"], 18.42)
        self.assertEqual(parsed_vix["2026-12-24"], 18.75)

        # 2. Margin unit normalizer (yuan, yi-yuan, trillion-yuan)
        self.assertEqual(normalize_margin_trillion(1.88e12), 1.88)
        self.assertEqual(normalize_margin_trillion(18850.5), 1.885)
        self.assertEqual(normalize_margin_trillion(1.92), 1.92)
        self.assertIsNone(normalize_margin_trillion("-"))

        # 3. Eastmoney China/US Treasury parser (direct spread & US10-US2 fallback)
        treasury_rows = [
            {
                "SOLAR_DATE": "2026-12-23 00:00:00",
                "EMM00166466": 1.72,
                "EMG00001310": 4.45,
                "EMG00001306": 4.10,
                "EMG01339436": 0.35,
            },
            {
                "SOLAR_DATE": "2026-12-24",
                "EMM00166466": 1.71,
                "EMG00001310": 4.50,
                "EMG00001306": 4.12,
                "EMG01339436": None,
            },
        ]
        bonds = parse_em_treasury_rows(treasury_rows)
        self.assertEqual(bonds["cn_10y_yield"][-1], ("2026-12-24", 1.71))
        self.assertEqual(bonds["us_10y_yield"][-1], ("2026-12-24", 4.5))
        self.assertEqual(bonds["us_10y_2y_spread"], [("2026-12-23", 35.0), ("2026-12-24", 38.0)])

        # 4. Sahm Rule exact computation from monthly UNRATE
        # 14 months flat at 3.5%, then rising to 4.1% -> MA3 rises by 0.40pp at month 17
        months = [f"2025-{m:02d}-01" for m in range(1, 13)] + [f"2026-{m:02d}-01" for m in range(1, 7)]
        vals = [3.5] * 14 + [3.8, 4.0, 4.3, 4.4]
        sahm_pts = compute_sahm_from_unrate(list(zip(months, vals)))
        self.assertEqual(sahm_pts[0], ("2026-03-01", 0.1))  # MA3=(3.5+3.5+3.8)/3=3.6 -> 0.10
        self.assertEqual(sahm_pts[-1], ("2026-06-01", 0.73))  # MA3=(4.0+4.3+4.4)/3=4.233 -> 0.73

        # 5. End-to-end Eastmoney US bonds & US macro fallbacks via stub client
        class _EmStub:
            def get_json(self, url: str, headers=None, timeout=None) -> dict:
                if "RPTA_WEB_TREASURYYIELD" in url:
                    return {"result": {"data": treasury_rows}}
                if "EMG00000733" in url:
                    return {
                        "result": {
                            "data": [{"REPORT_DATE": "2026-11-01 00:00:00", "VALUE": 2.7}]
                        }
                    }
                if "EMG00001039" in url:
                    return {
                        "result": {
                            "data": [
                                {"REPORT_DATE": f"{dt} 00:00:00", "VALUE": v}
                                for dt, v in zip(months, vals)
                            ]
                        }
                    }
                return {"result": {"data": []}}

        stub = _EmStub()
        fb_bonds = collect_eastmoney_us_bonds_fallback(stub, {"us_10y_yield", "us_10y_2y_spread"})  # type: ignore[arg-type]
        self.assertEqual(set(fb_bonds.live_indicators), {"us_10y_yield", "us_10y_2y_spread"})

        fb_macro = collect_eastmoney_us_macro_fallback(
            stub, {"us_cpi_yoy", "us_unrate", "us_sahm_rule"}  # type: ignore[arg-type]
        )
        self.assertEqual(set(fb_macro.live_indicators), {"us_cpi_yoy", "us_unrate", "us_sahm_rule"})

    def test_kbwb_proxy_fallback_for_kbw_spx_rel_1m(self) -> None:
        from backend.app.collectors.yahoo import collect_yahoo

        # 25 trading days of synthetic klines: ^BKX fails everywhere, KBWB succeeds on Eastmoney
        dates = [f"2026-11-{d:02d}" for d in range(1, 26)]
        spx_klines = [f"{dt},5000,{5000 + i * 10},5000,5000,1,1,0" for i, dt in enumerate(dates)]
        kbwb_klines = [f"{dt},60,{60 + i * 0.5},60,60,1,1,0" for i, dt in enumerate(dates)]

        class _YahooStub:
            def get_json(self, url: str, headers=None, timeout=None) -> dict:
                if "secid=100.SPX" in url:
                    return {"data": {"klines": spx_klines}}
                if "secid=105.KBWB" in url:
                    return {"data": {"klines": kbwb_klines}}
                raise RuntimeError("mock unavailable")

            def get_text(self, url: str, headers=None, timeout=None) -> str:
                raise RuntimeError("mock unavailable")

        res = collect_yahoo(_YahooStub())  # type: ignore[arg-type]
        self.assertIn("kbw_spx_rel_1m", res.live_indicators)
        self.assertNotIn("raw:^BKX", res.errors)
        kbw_recs = [r for r in res.records if r["indicator_code"] == "kbw_spx_rel_1m"]
        self.assertGreaterEqual(len(kbw_recs), 5)
        self.assertEqual(kbw_recs[-1]["extra"]["bank_proxy"], "KBWB")

    def test_scheduler_live_path_with_fallbacks_and_derived_live(self) -> None:
        from unittest.mock import patch

        from backend.app.collectors.base import CollectorResult

        orchestrator = self.app.state.orchestrator

        def _fake_fred(_client):
            return CollectorResult(
                source_group="fred",
                errors={"us_10y_yield": "timeout", "us_10y_2y_spread": "timeout", "us_cpi_yoy": "timeout"},
            )

        def _fake_yahoo(_client):
            return CollectorResult(
                source_group="yahoo",
                records=[{"indicator_code": "vix", "obs_date": "2026-12-24", "value": 18.5, "source_status": "live"}],
                live_indicators=["vix"],
            )

        def _fake_em(_client):
            return CollectorResult(
                source_group="eastmoney",
                records=[
                    {"indicator_code": "cn_10y_yield", "obs_date": "2026-12-24", "value": 1.72, "source_status": "live"},
                    {"indicator_code": "csi300_pe_ttm", "obs_date": "2026-12-24", "value": 12.5, "source_status": "live"},
                ],
                live_indicators=["cn_10y_yield", "csi300_pe_ttm"],
            )

        def _fake_em_bonds(_client, _missing):
            return CollectorResult(
                source_group="eastmoney_us_bonds_fallback",
                records=[
                    {"indicator_code": "us_10y_yield", "obs_date": "2026-12-24", "value": 4.45, "source_status": "live"},
                    {"indicator_code": "us_10y_2y_spread", "obs_date": "2026-12-24", "value": 35.0, "source_status": "live"},
                ],
                live_indicators=["us_10y_yield", "us_10y_2y_spread"],
            )

        def _fake_em_macro(_client, _missing):
            return CollectorResult(
                source_group="eastmoney_us_macro_fallback",
                records=[
                    {"indicator_code": "us_cpi_yoy", "obs_date": "2026-11-01", "value": 2.7, "source_status": "live"},
                ],
                live_indicators=["us_cpi_yoy"],
            )

        with (
            patch("backend.app.scheduler.collect_fred", side_effect=_fake_fred),
            patch("backend.app.scheduler.collect_yahoo", side_effect=_fake_yahoo),
            patch("backend.app.scheduler.collect_eastmoney", side_effect=_fake_em),
            patch("backend.app.scheduler.collect_eastmoney_us_bonds_fallback", side_effect=_fake_em_bonds),
            patch("backend.app.scheduler.collect_eastmoney_us_macro_fallback", side_effect=_fake_em_macro),
            patch("backend.app.scheduler.collect_ai_compute", return_value=CollectorResult(source_group="ai_compute")),
        ):
            outcome = orchestrator._run_collection_sync(scope="all", allow_live=True)

        live_set = set(outcome["details"]["live_indicators"])
        self.assertIn("us_10y_yield", live_set)
        self.assertIn("us_10y_2y_spread", live_set)
        self.assertIn("us_cpi_yoy", live_set)
        self.assertIn("ashare_erp", live_set)
        self.assertIn("cn_us_10y_spread", live_set)
        self.assertNotIn("fred", outcome["details"]["error_groups"])

    def test_ai_analysis_override_and_stale_fallback(self) -> None:
        from datetime import datetime, timezone

        from backend.app.collectors.composite import (
            apply_ai_analysis_override,
            build_executive_conclusion,
            build_section_conclusions,
        )

        db: Database = self.app.state.db
        snaps = build_indicator_snapshots(db)
        crisis = build_crisis_monitor(snaps)
        base_sec = build_section_conclusions(snaps, crisis)
        base_exec = build_executive_conclusion(snaps, crisis, base_sec)

        # 1. Valid fresh Antigravity AI analysis overrides conclusions cleanly
        fresh_path = Path(self.tmp.name) / "ai_analysis_fresh.json"
        fresh_path.write_text(
            json.dumps(
                {
                    "generated_at": "2026-12-26T08:00:00+00:00",
                    "as_of_date": "2026-12-26",
                    "valid_days": 14,
                    "source_label": "Antigravity AI 深度研判",
                    "executive_conclusion": {
                        "stance": "自定义AI立场",
                        "status": "warning",
                        "headline": "由 Antigravity 生成的跨市场深度主线结论。",
                        "crisis_note": "自定义危机推演摘要。",
                    },
                    "section_conclusions": {
                        "macro": {
                            "badge": "AI 宏观标签",
                            "status": "warning",
                            "headline": "AI 宏观主线结论",
                            "bullets": ["要点1", "要点2", "要点3"],
                            "watchpoint": "AI 重点观察",
                        }
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        now = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
        ov_sec, ov_exec = apply_ai_analysis_override(base_sec, base_exec, fresh_path, as_of_now=now)
        self.assertEqual(ov_exec["analysis_meta"]["mode"], "antigravity_ai")
        self.assertEqual(ov_exec["stance"], "自定义AI立场")
        self.assertEqual(ov_sec["macro"]["analysis_mode"], "antigravity_ai")
        self.assertEqual(ov_sec["macro"]["badge"], "AI 宏观标签")
        self.assertEqual(ov_sec["ashare"]["analysis_mode"], "rule_engine")

        # 2. Stale file (> valid_days) automatically falls back to rule engine
        later = datetime(2027, 1, 20, 0, 0, tzinfo=timezone.utc)
        fb_sec, fb_exec = apply_ai_analysis_override(base_sec, base_exec, fresh_path, as_of_now=later)
        self.assertEqual(fb_exec["analysis_meta"]["mode"], "rule_engine")
        self.assertEqual(fb_exec["stance"], base_exec["stance"])
        self.assertEqual(fb_sec["macro"]["badge"], base_sec["macro"]["badge"])

        # 3. Malformed JSON falls back safely without raising
        broken_path = Path(self.tmp.name) / "broken.json"
        broken_path.write_text("{not valid json", encoding="utf-8")
        br_sec, br_exec = apply_ai_analysis_override(base_sec, base_exec, broken_path, as_of_now=now)
        self.assertEqual(br_exec["analysis_meta"]["mode"], "rule_engine")
        self.assertEqual(br_sec["macro"]["headline"], base_sec["macro"]["headline"])

    def test_indicators_history_and_filtering(self) -> None:
        res_all = self._get("/api/indicators")
        self.assertEqual(res_all.status, 200)
        self.assertEqual(json.loads(res_all.data.decode("utf-8"))["total"], 44)

        res_search = self._get("/api/indicators", params={"q": "国家队"})
        self.assertEqual(res_search.status, 200)
        search_data = json.loads(res_search.data.decode("utf-8"))
        found_codes = [item["code"] for item in search_data["items"]]
        self.assertIn("ashare_national_team_signal", found_codes)

        res_exact = self._get("/api/indicators", params={"q": "ashare_national_team_signal"})
        self.assertEqual(res_exact.status, 200)
        self.assertEqual(json.loads(res_exact.data.decode("utf-8"))["total"], 1)

        res_hist = self._get("/api/indicators/brent_crude/history", params={"range": "3m"})
        self.assertEqual(res_hist.status, 200)
        payload = json.loads(res_hist.data.decode("utf-8"))
        self.assertGreater(len(payload["points"]), 20)
        self.assertIsNotNone(payload["stats"]["avg"])

    def test_manual_refresh_and_exports(self) -> None:
        ref = self._post_json("/api/jobs/refresh", {"scope": "all", "allow_live": False})
        self.assertEqual(ref.status, 200)
        ref_data = json.loads(ref.data.decode("utf-8"))
        self.assertFalse(ref_data["skipped"])
        self.assertGreaterEqual(ref_data["structured_count"], 6)

        runs = self._get("/api/jobs/runs")
        self.assertEqual(runs.status, 200)
        self.assertGreaterEqual(json.loads(runs.data.decode("utf-8"))["total"], 2)

        csv_resp = self._get("/api/export/csv")
        self.assertEqual(csv_resp.status, 200)
        csv_text = csv_resp.data.decode("utf-8")
        self.assertIn("布伦特原油期货", csv_text)
        self.assertIn("A股国家队宽基ETF组合信号", csv_text)

        json_resp = self._get("/api/export/json")
        self.assertEqual(json_resp.status, 200)
        parsed = json.loads(json_resp.data.decode("utf-8"))
        self.assertEqual(parsed["indicator_count"], 44)
        self.assertIn("crisis_monitor", parsed)

        md_resp = self._get("/api/export/markdown", params={"download": "false"})
        self.assertEqual(md_resp.status, 200)
        md_text = md_resp.data.decode("utf-8")
        self.assertIn("AI硬件调整 → 全球经济危机传导检查表", md_text)
        self.assertIn("A股国家队宽基 ETF 组合信号速览", md_text)
        self.assertIn("CoreWeave", md_text)

    def test_frontend_static_served(self) -> None:
        resp = self._get("/")
        self.assertEqual(resp.status, 200)
        html = resp.data.decode("utf-8")
        self.assertIn("MarketPulse", html)
        self.assertIn("./js/app.js", html)

    def test_static_site_builder(self) -> None:
        from backend.scripts.build_static_site import build_static_site

        out_dir = Path(self.tmp.name) / "dist_out"
        summary = build_static_site(
            output_dir=out_dir,
            cfg=self.cfg,
            allow_live=False,
            trigger_type="test_static",
        )
        self.assertEqual(summary["indicator_count"], 44)
        self.assertTrue((out_dir / ".nojekyll").exists())
        index_html = (out_dir / "index.html").read_text(encoding="utf-8")
        self.assertIn("window.__MP_STATIC__ = true", index_html)

        overview = json.loads((out_dir / "data" / "overview.json").read_text(encoding="utf-8"))
        self.assertEqual(overview["indicator_count"], 44)
        self.assertEqual(overview["deployment_mode"], "static_pages")
        self.assertIn("executive_conclusion", overview)
        self.assertEqual(
            set(overview["section_conclusions"].keys()),
            {"macro", "markets", "ashare", "ai_compute"},
        )
        for sec in overview["section_conclusions"].values():
            self.assertTrue(sec["headline"])
            self.assertEqual(len(sec["bullets"]), 3)
            self.assertTrue(sec["watchpoint"])

        hist_files = list((out_dir / "data" / "history").glob("*.json"))
        self.assertEqual(len(hist_files), 44)
        self.assertTrue((out_dir / "data" / "exports" / "market_monitor.csv").exists())
        self.assertTrue((out_dir / "data" / "exports" / "market_monitor.json").exists())
        md = (out_dir / "data" / "exports" / "market_daily_report.md").read_text(encoding="utf-8")
        self.assertIn("AI硬件调整 → 全球经济危机传导检查表", md)
        self.assertIn("## 核心总览结论", md)
        self.assertIn("板块结论", md)


if __name__ == "__main__":
    unittest.main()
