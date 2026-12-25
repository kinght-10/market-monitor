from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from .metrics_catalog import INDICATOR_MAP, INDICATORS

RANGE_DAYS: dict[str, int | None] = {
    "1m": 32,
    "3m": 95,
    "6m": 185,
    "1y": 370,
    "all": None,
}


class Database:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS indicators (
                    code TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    sub_category TEXT NOT NULL,
                    unit TEXT NOT NULL,
                    frequency TEXT NOT NULL,
                    source_name TEXT NOT NULL,
                    source_kind TEXT NOT NULL,
                    decimals INTEGER NOT NULL DEFAULT 2,
                    polarity TEXT NOT NULL DEFAULT 'neutral',
                    description TEXT NOT NULL,
                    formula_or_note TEXT NOT NULL,
                    thresholds_json TEXT NOT NULL DEFAULT '{}',
                    is_crisis_core INTEGER NOT NULL DEFAULT 0,
                    crisis_layer TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS observations (
                    indicator_code TEXT NOT NULL,
                    obs_date TEXT NOT NULL,
                    value REAL NOT NULL,
                    source_status TEXT NOT NULL DEFAULT 'seed',
                    extra_json TEXT NOT NULL DEFAULT '{}',
                    fetched_at TEXT NOT NULL,
                    PRIMARY KEY (indicator_code, obs_date),
                    FOREIGN KEY (indicator_code) REFERENCES indicators(code) ON DELETE CASCADE
                );

                CREATE INDEX IF NOT EXISTS idx_obs_code_date
                ON observations(indicator_code, obs_date DESC);

                CREATE TABLE IF NOT EXISTS fetch_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trigger_type TEXT NOT NULL,
                    scope TEXT NOT NULL DEFAULT 'all',
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    status TEXT NOT NULL,
                    live_count INTEGER NOT NULL DEFAULT 0,
                    structured_count INTEGER NOT NULL DEFAULT 0,
                    fallback_count INTEGER NOT NULL DEFAULT 0,
                    alerts_count INTEGER NOT NULL DEFAULT 0,
                    details_json TEXT NOT NULL DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS alert_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    indicator_code TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    triggered_value REAL NOT NULL,
                    obs_date TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (indicator_code) REFERENCES indicators(code) ON DELETE CASCADE
                );
                """
            )
            self._sync_catalog(conn)

    def _sync_catalog(self, conn: sqlite3.Connection) -> None:
        for spec in INDICATORS:
            conn.execute(
                """
                INSERT INTO indicators (
                    code, name, category, sub_category, unit, frequency,
                    source_name, source_kind, decimals, polarity,
                    description, formula_or_note, thresholds_json,
                    is_crisis_core, crisis_layer
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(code) DO UPDATE SET
                    name=excluded.name,
                    category=excluded.category,
                    sub_category=excluded.sub_category,
                    unit=excluded.unit,
                    frequency=excluded.frequency,
                    source_name=excluded.source_name,
                    source_kind=excluded.source_kind,
                    decimals=excluded.decimals,
                    polarity=excluded.polarity,
                    description=excluded.description,
                    formula_or_note=excluded.formula_or_note,
                    thresholds_json=excluded.thresholds_json,
                    is_crisis_core=excluded.is_crisis_core,
                    crisis_layer=excluded.crisis_layer
                """,
                (
                    spec.code,
                    spec.name,
                    spec.category,
                    spec.sub_category,
                    spec.unit,
                    spec.frequency,
                    spec.source_name,
                    spec.source_kind,
                    spec.decimals,
                    spec.polarity,
                    spec.description,
                    spec.formula_or_note,
                    json.dumps(spec.thresholds, ensure_ascii=False),
                    1 if spec.is_crisis_core else 0,
                    spec.crisis_layer,
                ),
            )

    def has_observations(self) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM observations").fetchone()
            return bool(row and row["cnt"] > 0)

    def upsert_observations(
        self,
        records: list[dict[str, Any]],
        overwrite_seed_only: bool = False,
        sync_structured_codes: set[str] | None = None,
    ) -> int:
        if not records and not sync_structured_codes:
            return 0
        now_iso = datetime.now(timezone.utc).isoformat()
        written = 0
        live_dates_by_code: dict[str, list[str]] = {}
        structured_dates_by_code: dict[str, set[str]] = {}
        for rec in records:
            code = rec.get("indicator_code")
            if code not in INDICATOR_MAP:
                continue
            obs_date = str(rec["obs_date"])[:10]
            src = rec.get("source_status", "live")
            if src == "live":
                live_dates_by_code.setdefault(code, []).append(obs_date)
            elif src == "structured":
                structured_dates_by_code.setdefault(code, set()).add(obs_date)

        with self.connect() as conn:
            # Reconcile structured fundamentals: drop obsolete seed/structured rows when JSON changes
            if sync_structured_codes:
                for code in sync_structured_codes:
                    if code not in INDICATOR_MAP:
                        continue
                    valid_dates = structured_dates_by_code.get(code, set())
                    conn.execute(
                        "DELETE FROM observations WHERE indicator_code=? AND source_status='seed'",
                        (code,),
                    )
                    if valid_dates:
                        placeholders = ",".join("?" for _ in valid_dates)
                        conn.execute(
                            f"DELETE FROM observations WHERE indicator_code=? AND source_status='structured' AND obs_date NOT IN ({placeholders})",
                            (code, *sorted(valid_dates)),
                        )
                    else:
                        conn.execute(
                            "DELETE FROM observations WHERE indicator_code=? AND source_status='structured'",
                            (code,),
                        )

            for code, dates in live_dates_by_code.items():
                if len(dates) >= 10:
                    conn.execute(
                        "DELETE FROM observations WHERE indicator_code=? AND source_status='seed'",
                        (code,),
                    )
                else:
                    conn.execute(
                        "DELETE FROM observations WHERE indicator_code=? AND source_status='seed' AND obs_date > ?",
                        (code, max(dates)),
                    )
            for rec in records:
                code = rec["indicator_code"]
                if code not in INDICATOR_MAP:
                    continue
                obs_date = str(rec["obs_date"])[:10]
                value = float(rec["value"])
                source_status = rec.get("source_status", "live")
                extra_json = json.dumps(rec.get("extra", {}), ensure_ascii=False)
                fetched_at = rec.get("fetched_at", now_iso)

                if overwrite_seed_only:
                    existing = conn.execute(
                        "SELECT source_status FROM observations WHERE indicator_code=? AND obs_date=?",
                        (code, obs_date),
                    ).fetchone()
                    if existing and existing["source_status"] in {"live", "structured"}:
                        continue

                conn.execute(
                    """
                    INSERT INTO observations (
                        indicator_code, obs_date, value, source_status, extra_json, fetched_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(indicator_code, obs_date) DO UPDATE SET
                        value=excluded.value,
                        source_status=excluded.source_status,
                        extra_json=CASE
                            WHEN excluded.extra_json != '{}' THEN excluded.extra_json
                            ELSE observations.extra_json
                        END,
                        fetched_at=excluded.fetched_at
                    """,
                    (code, obs_date, value, source_status, extra_json, fetched_at),
                )
                written += 1
        return written

    def get_series(
        self, indicator_code: str, range_key: str = "all"
    ) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT obs_date, value, source_status, extra_json, fetched_at
                FROM observations
                WHERE indicator_code = ?
                ORDER BY obs_date ASC
                """,
                (indicator_code,),
            ).fetchall()

        points = [
            {
                "date": r["obs_date"],
                "value": float(r["value"]),
                "source_status": r["source_status"],
                "extra": json.loads(r["extra_json"] or "{}"),
                "fetched_at": r["fetched_at"],
            }
            for r in rows
        ]
        if not points:
            return []

        days = RANGE_DAYS.get(range_key, None)
        if days is None:
            return points

        latest_dt = datetime.strptime(points[-1]["date"], "%Y-%m-%d")
        cutoff = (latest_dt - timedelta(days=days)).strftime("%Y-%m-%d")
        filtered = [p for p in points if p["date"] >= cutoff]
        # Ensure at least 2 points for low-frequency series (monthly/quarterly)
        if len(filtered) < 3 and len(points) >= 3:
            return points[-min(6, len(points)) :]
        return filtered

    def get_all_series_map(self) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {spec.code: [] for spec in INDICATORS}
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT indicator_code, obs_date, value, source_status, extra_json, fetched_at
                FROM observations
                ORDER BY indicator_code ASC, obs_date ASC
                """
            ).fetchall()
        for r in rows:
            code = r["indicator_code"]
            if code in result:
                result[code].append(
                    {
                        "date": r["obs_date"],
                        "value": float(r["value"]),
                        "source_status": r["source_status"],
                        "extra": json.loads(r["extra_json"] or "{}"),
                        "fetched_at": r["fetched_at"],
                    }
                )
        return result

    def replace_alerts(self, alerts: list[dict[str, Any]]) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.connect() as conn:
            conn.execute("DELETE FROM alert_events")
            for a in alerts:
                conn.execute(
                    """
                    INSERT INTO alert_events (
                        indicator_code, severity, title, message,
                        triggered_value, obs_date, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        a["indicator_code"],
                        a["severity"],
                        a["title"],
                        a["message"],
                        float(a["triggered_value"]),
                        str(a["obs_date"]),
                        a.get("created_at", now_iso),
                    ),
                )

    def get_alerts(self) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT a.id, a.indicator_code, a.severity, a.title, a.message,
                       a.triggered_value, a.obs_date, a.created_at,
                       i.name AS indicator_name, i.category, i.unit, i.is_crisis_core
                FROM alert_events a
                JOIN indicators i ON i.code = a.indicator_code
                ORDER BY
                    CASE a.severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                    i.is_crisis_core DESC,
                    a.id ASC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    def create_fetch_run(self, trigger_type: str, scope: str = "all") -> int:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO fetch_runs (trigger_type, scope, started_at, status)
                VALUES (?, ?, ?, 'running')
                """,
                (trigger_type, scope, now_iso),
            )
            return int(cur.lastrowid)

    def finish_fetch_run(
        self,
        run_id: int,
        status: str,
        live_count: int,
        structured_count: int,
        fallback_count: int,
        alerts_count: int,
        details: dict[str, Any],
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE fetch_runs
                SET finished_at=?, status=?, live_count=?, structured_count=?,
                    fallback_count=?, alerts_count=?, details_json=?
                WHERE id=?
                """,
                (
                    now_iso,
                    status,
                    live_count,
                    structured_count,
                    fallback_count,
                    alerts_count,
                    json.dumps(details, ensure_ascii=False),
                    run_id,
                ),
            )

    def get_fetch_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, trigger_type, scope, started_at, finished_at, status,
                       live_count, structured_count, fallback_count, alerts_count, details_json
                FROM fetch_runs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["details"] = json.loads(item.pop("details_json") or "{}")
            out.append(item)
        return out
