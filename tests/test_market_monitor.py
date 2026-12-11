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
                {"indicator_code": "us_hy_oas", "obs_date": "2026-12-12", "value": 520.0, "source_status": "live"},
                {"indicator_code": "gpu_h100_hourly", "obs_date": "2026-12-12", "value": 1.45, "source_status": "live"},
                {"indicator_code": "kbw_spx_rel_1m", "obs_date": "2026-12-12", "value": -8.2, "source_status": "live"},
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
        self.assertGreaterEqual(ref_data["structured_count"], 5)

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
