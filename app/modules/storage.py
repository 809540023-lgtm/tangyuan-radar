"""第 1 條 SQLite 資料層與來源健康狀態／熔斷器管理。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.modules.normalizer import canonicalize_fb_url, compute_dedup_key, detect_regions, normalize_text

TAIPEI_TZ = timezone(timedelta(hours=8))

# 連續失敗 2 次降頻、3 次自動熔斷停機
DEFAULT_DEGRADE_THRESHOLD = 2
DEFAULT_TRIP_THRESHOLD = 3


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RadarRepository:
    """管理來源健康狀態、原始採集貼文、每次巡檢日誌與人工抽查對照。"""

    def __init__(
        self,
        db_path: str | Path,
        degrade_after: int = DEFAULT_DEGRADE_THRESHOLD,
        trip_after: int = DEFAULT_TRIP_THRESHOLD,
    ) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.degrade_after = degrade_after
        self.trip_after = trip_after
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sources (
                    source_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    track TEXT NOT NULL,
                    url TEXT NOT NULL,
                    visibility TEXT NOT NULL DEFAULT 'private',
                    tier INTEGER NOT NULL DEFAULT 1,
                    interval_minutes INTEGER NOT NULL DEFAULT 45,
                    status TEXT NOT NULL DEFAULT 'healthy',
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_success_at TEXT,
                    last_failure_at TEXT,
                    last_error TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS raw_listings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT NOT NULL UNIQUE,
                    source_id TEXT NOT NULL,
                    track TEXT NOT NULL,
                    group_name TEXT,
                    post_url TEXT,
                    canonical_url TEXT,
                    author_name TEXT,
                    posted_at TEXT,
                    raw_text TEXT NOT NULL,
                    image_urls_json TEXT NOT NULL DEFAULT '[]',
                    detected_regions_json TEXT NOT NULL DEFAULT '[]',
                    ingested_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS fetch_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id TEXT NOT NULL,
                    track TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    http_status INTEGER,
                    items_received INTEGER NOT NULL DEFAULT 0,
                    items_inserted INTEGER NOT NULL DEFAULT 0,
                    items_duplicated INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    account_alert INTEGER NOT NULL DEFAULT 0,
                    error_message TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS manual_audits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_id TEXT NOT NULL,
                    audit_slot TEXT NOT NULL,
                    actual_relevant_posts INTEGER NOT NULL,
                    captured_relevant_posts INTEGER NOT NULL,
                    notes TEXT,
                    audited_at TEXT NOT NULL
                );
                """
            )

    def upsert_source(
        self,
        source_id: str,
        name: str,
        track: str,
        url: str,
        visibility: str = "private",
        tier: int = 1,
        interval_minutes: int = 45,
    ) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sources (
                    source_id, name, track, url, visibility, tier, interval_minutes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    name = excluded.name,
                    track = excluded.track,
                    url = excluded.url,
                    visibility = excluded.visibility,
                    tier = excluded.tier,
                    interval_minutes = excluded.interval_minutes,
                    updated_at = excluded.updated_at
                """,
                (source_id, name, track, url, visibility, tier, interval_minutes, now),
            )

    def get_source(self, source_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sources WHERE source_id = ?", (source_id,)).fetchone()
            return dict(row) if row else None

    def list_sources(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM sources ORDER BY tier ASC, source_id ASC").fetchall()
            return [dict(r) for r in rows]

    def is_source_tripped(self, source_id: str) -> bool:
        src = self.get_source(source_id)
        return bool(src and src["status"] == "tripped")

    def reset_source_breaker(self, source_id: str) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sources
                SET status = 'healthy', consecutive_failures = 0, last_error = NULL, updated_at = ?
                WHERE source_id = ?
                """,
                (now, source_id),
            )

    def ingest_posts(
        self,
        source_id: str,
        track: str,
        group_name: str,
        posts: list[dict[str, Any]],
        latency_ms: int = 0,
        http_status: int | None = 200,
    ) -> dict[str, int]:
        """寫入採集貼文並自動去重，同時更新來源健康狀態為 healthy。"""
        now = utc_now_iso()
        inserted = 0
        duplicated = 0

        if not self.get_source(source_id):
            self.upsert_source(source_id=source_id, name=group_name or source_id, track=track, url="")

        with self._connect() as conn:
            for item in posts:
                post_url = (item.get("post_url") or "").strip()
                raw_text = normalize_text(item.get("raw_text") or "")
                if not post_url and not raw_text:
                    continue
                canon_url = canonicalize_fb_url(post_url)
                dedup_key = compute_dedup_key(post_url, raw_text)
                regions = detect_regions(f"{group_name} {raw_text}")
                image_urls = item.get("image_urls") or []

                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO raw_listings (
                        dedup_key, source_id, track, group_name, post_url, canonical_url,
                        author_name, posted_at, raw_text, image_urls_json, detected_regions_json, ingested_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        dedup_key,
                        source_id,
                        track,
                        group_name,
                        post_url,
                        canon_url,
                        item.get("author_name") or "",
                        item.get("posted_at") or "",
                        raw_text,
                        json.dumps(image_urls, ensure_ascii=False),
                        json.dumps(regions, ensure_ascii=False),
                        now,
                    ),
                )
                if cursor.rowcount > 0:
                    inserted += 1
                else:
                    duplicated += 1

            conn.execute(
                """
                UPDATE sources
                SET status = 'healthy',
                    consecutive_failures = 0,
                    last_success_at = ?,
                    last_error = NULL,
                    updated_at = ?
                WHERE source_id = ?
                """,
                (now, now, source_id),
            )
            conn.execute(
                """
                INSERT INTO fetch_runs (
                    source_id, track, outcome, http_status,
                    items_received, items_inserted, items_duplicated,
                    latency_ms, account_alert, error_message, created_at
                ) VALUES (?, ?, 'success', ?, ?, ?, ?, ?, 0, NULL, ?)
                """,
                (source_id, track, http_status, len(posts), inserted, duplicated, latency_ms, now),
            )

        return {"received": len(posts), "inserted": inserted, "duplicated": duplicated}

    def record_failure(
        self,
        source_id: str,
        track: str,
        error_message: str,
        http_status: int | None = None,
        latency_ms: int = 0,
        immediate_trip: bool = False,
        account_alert: bool = False,
    ) -> dict[str, Any]:
        """記錄失敗並依熔斷規則切換狀態（連敗 2 次 degraded、3 次或安全警報立刻 tripped）。"""
        now = utc_now_iso()
        src = self.get_source(source_id)
        if not src:
            self.upsert_source(source_id=source_id, name=source_id, track=track, url="")
            consecutive = 1
        else:
            consecutive = int(src["consecutive_failures"]) + 1

        if immediate_trip or account_alert or consecutive >= self.trip_after:
            new_status = "tripped"
        elif consecutive >= self.degrade_after:
            new_status = "degraded"
        else:
            new_status = "healthy"

        with self._connect() as conn:
            conn.execute(
                """
                UPDATE sources
                SET status = ?,
                    consecutive_failures = ?,
                    last_failure_at = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE source_id = ?
                """,
                (new_status, consecutive, now, error_message, now, source_id),
            )
            conn.execute(
                """
                INSERT INTO fetch_runs (
                    source_id, track, outcome, http_status,
                    items_received, items_inserted, items_duplicated,
                    latency_ms, account_alert, error_message, created_at
                ) VALUES (?, ?, 'failure', ?, 0, 0, 0, ?, ?, ?, ?)
                """,
                (
                    source_id,
                    track,
                    http_status,
                    latency_ms,
                    1 if account_alert else 0,
                    error_message,
                    now,
                ),
            )

        return {"source_id": source_id, "status": new_status, "consecutive_failures": consecutive}

    def record_manual_audit(
        self,
        source_id: str,
        audit_slot: str,
        actual_relevant_posts: int,
        captured_relevant_posts: int,
        notes: str = "",
    ) -> int:
        now = utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO manual_audits (
                    source_id, audit_slot, actual_relevant_posts, captured_relevant_posts, notes, audited_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (source_id, audit_slot, actual_relevant_posts, captured_relevant_posts, notes, now),
            )
            return int(cur.lastrowid)

    def build_phase1_report(self, hours: int = 72) -> dict[str, Any]:
        """計算指定時數內的成功率、漏抓率、帳號風險與第 1 條驗收判定。"""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        with self._connect() as conn:
            runs = conn.execute(
                "SELECT * FROM fetch_runs WHERE created_at >= ?", (cutoff,)
            ).fetchall()
            audits = conn.execute(
                "SELECT * FROM manual_audits WHERE audited_at >= ?", (cutoff,)
            ).fetchall()
            total_unique_listings = conn.execute(
                "SELECT COUNT(*) FROM raw_listings WHERE ingested_at >= ?", (cutoff,)
            ).fetchone()[0]

        total_runs = len(runs)
        success_runs = sum(1 for r in runs if r["outcome"] == "success")
        account_alerts = sum(int(r["account_alert"]) for r in runs)
        avg_latency_ms = round(sum(int(r["latency_ms"]) for r in runs) / total_runs, 1) if total_runs else 0.0
        success_rate = round((success_runs / total_runs) * 100.0, 2) if total_runs else 0.0

        total_actual = sum(int(a["actual_relevant_posts"]) for a in audits)
        total_captured = sum(int(a["captured_relevant_posts"]) for a in audits)
        if total_actual > 0:
            miss_rate = round(max(0.0, (total_actual - total_captured) / total_actual) * 100.0, 2)
        else:
            miss_rate = None

        checks = {
            "zero_account_alerts": account_alerts == 0,
            "success_rate_ge_90": total_runs > 0 and success_rate >= 90.0,
            "miss_rate_le_20": miss_rate is not None and miss_rate <= 20.0,
        }
        verdict = "PASS" if all(checks.values()) else "FAIL_OR_PENDING"

        return {
            "window_hours": hours,
            "generated_at": utc_now_iso(),
            "total_runs": total_runs,
            "success_runs": success_runs,
            "success_rate_pct": success_rate,
            "avg_latency_ms": avg_latency_ms,
            "unique_listings_stored": total_unique_listings,
            "account_alerts": account_alerts,
            "manual_audit_samples": len(audits),
            "actual_relevant_posts": total_actual,
            "captured_relevant_posts": total_captured,
            "miss_rate_pct": miss_rate,
            "acceptance_checks": checks,
            "verdict": verdict,
            "sources": self.list_sources(),
        }


def get_default_repo() -> RadarRepository:
    db_path = os.getenv("RADAR_DB_PATH", "data/radar_phase1.db")
    return RadarRepository(db_path=db_path)
