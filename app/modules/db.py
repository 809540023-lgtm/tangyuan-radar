"""第 2 條統一資料庫層：支援本機 SQLite 與正式 Supabase PostgreSQL 雙模式。"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DRIVE_CATALOG_FOLDER_ID = "1CETucRvT5d0zAMIDxO_VPeXDTVZ6k1y2"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class UnifiedRadarDB:
    """統一管理 9 張核心資料表，並透過視圖徹底隔離內部底價與公開型錄。"""

    def __init__(self, database_url: str | None = None) -> None:
        self.database_url = (
            database_url
            or os.getenv("DATABASE_URL")
            or os.getenv("RADAR_DATABASE_URL")
            or "sqlite:///data/tangyuan_radar.db"
        ).strip()
        if self.database_url.startswith("postgres://"):
            self.database_url = "postgresql://" + self.database_url[len("postgres://"):]
        self.is_postgres = self.database_url.startswith(("postgres://", "postgresql://"))
        if not self.is_postgres:
            raw_path = self.database_url.replace("sqlite:///", "", 1)
            self.sqlite_path = Path(raw_path)
            self.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        if self.is_postgres:
            import psycopg
            from psycopg.rows import dict_row

            conn = psycopg.connect(self.database_url, row_factory=dict_row, prepare_threshold=None)
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()
        else:
            conn = sqlite3.connect(self.sqlite_path, timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    def _p(self, sql: str) -> str:
        """將 ? 佔位符依後端自動轉為 PostgreSQL %s 或維持 SQLite ?。"""
        return sql.replace("?", "%s") if self.is_postgres else sql

    def _init_schema(self) -> None:
        if self.is_postgres:
            schema_file = Path(__file__).resolve().parent.parent / "sql" / "001_supabase_schema.sql"
            sql_text = schema_file.read_text(encoding="utf-8")
            with self._connect() as conn:
                conn.execute(sql_text)
            return

        with self._connect() as conn:
            conn.executescript(
                f"""
                CREATE TABLE IF NOT EXISTS sources (
                    source_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    track TEXT NOT NULL,
                    url TEXT NOT NULL,
                    category TEXT DEFAULT '',
                    visibility TEXT NOT NULL DEFAULT 'private',
                    tier INTEGER NOT NULL DEFAULT 1,
                    interval_minutes INTEGER NOT NULL DEFAULT 45,
                    status TEXT NOT NULL DEFAULT 'healthy',
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_success_at TEXT,
                    last_failure_at TEXT,
                    last_error TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS listings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dedup_key TEXT NOT NULL UNIQUE,
                    source_id TEXT NOT NULL REFERENCES sources(source_id) ON DELETE RESTRICT,
                    track TEXT NOT NULL,
                    group_name TEXT DEFAULT '',
                    post_url TEXT DEFAULT '',
                    canonical_url TEXT DEFAULT '',
                    author_name TEXT DEFAULT '',
                    posted_at TEXT,
                    raw_text TEXT NOT NULL,
                    image_urls_json TEXT NOT NULL DEFAULT '[]',
                    detected_regions_json TEXT NOT NULL DEFAULT '[]',
                    asking_price INTEGER,
                    status TEXT NOT NULL DEFAULT 'new',
                    ingested_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS listing_analysis (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    listing_id INTEGER NOT NULL UNIQUE REFERENCES listings(id) ON DELETE CASCADE,
                    intent_type TEXT NOT NULL DEFAULT 'unknown',
                    equipment_category TEXT DEFAULT '待確認',
                    brand TEXT DEFAULT '待確認',
                    model TEXT DEFAULT '待確認',
                    voltage TEXT DEFAULT '待確認',
                    condition_grade TEXT DEFAULT '待確認',
                    region TEXT DEFAULT '待確認',
                    anomaly_score REAL DEFAULT 0,
                    suggested_bid INTEGER,
                    score_reason TEXT DEFAULT '',
                    model_used TEXT DEFAULT '',
                    analyzed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS inventory (
                    sku TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    brand TEXT DEFAULT '待確認',
                    model TEXT DEFAULT '待確認',
                    voltage TEXT DEFAULT '待確認',
                    dimensions TEXT DEFAULT '待確認',
                    condition_note TEXT DEFAULT '',
                    asking_price INTEGER,
                    floor_price INTEGER,
                    status TEXT NOT NULL DEFAULT 'pending_pricing',
                    photo_status TEXT NOT NULL DEFAULT 'pending_drive_sync',
                    drive_folder_id TEXT NOT NULL DEFAULT '{DRIVE_CATALOG_FOLDER_ID}',
                    drive_file_id TEXT DEFAULT '',
                    drive_view_url TEXT DEFAULT '',
                    warehouse_location TEXT DEFAULT '宜蘭倉庫',
                    internal_notes TEXT DEFAULT '',
                    updated_at TEXT NOT NULL
                );

                CREATE VIEW IF NOT EXISTS public_inventory_catalog AS
                SELECT
                    sku, name, category, brand, model, voltage, dimensions,
                    condition_note, asking_price, status, photo_status,
                    drive_view_url, warehouse_location, updated_at
                FROM inventory
                WHERE status IN ('ready', 'reserved')
                  AND asking_price IS NOT NULL;

                CREATE TABLE IF NOT EXISTS buyers (
                    buyer_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    contact_channel TEXT DEFAULT 'LINE',
                    contact_handle TEXT DEFAULT '',
                    region TEXT DEFAULT '',
                    business_type TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS buyer_needs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    buyer_id TEXT NOT NULL REFERENCES buyers(buyer_id) ON DELETE CASCADE,
                    category TEXT NOT NULL,
                    keywords TEXT NOT NULL,
                    max_budget INTEGER,
                    preferred_region TEXT DEFAULT '',
                    urgency TEXT DEFAULT 'normal',
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS leads (
                    lead_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    region TEXT DEFAULT '',
                    address_hint TEXT DEFAULT '',
                    source_url TEXT DEFAULT '',
                    signal_type TEXT DEFAULT 'closure',
                    estimated_items TEXT DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'new',
                    notes TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS price_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    external_id TEXT UNIQUE,
                    source_platform TEXT NOT NULL DEFAULT 'fb_marketplace',
                    title TEXT NOT NULL,
                    category TEXT DEFAULT '未分類',
                    brand TEXT DEFAULT '待確認',
                    model TEXT DEFAULT '待確認',
                    price INTEGER NOT NULL,
                    region TEXT DEFAULT '',
                    condition_note TEXT DEFAULT '',
                    listing_url TEXT DEFAULT '',
                    observed_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS alerts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    listing_id INTEGER NOT NULL REFERENCES listings(id) ON DELETE CASCADE,
                    channel TEXT NOT NULL DEFAULT 'telegram',
                    target_chat_id TEXT DEFAULT '',
                    alert_type TEXT NOT NULL DEFAULT 'high_value',
                    dedup_hash TEXT NOT NULL UNIQUE,
                    payload_json TEXT NOT NULL DEFAULT '{{}}',
                    sent_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS templates (
                    template_id TEXT PRIMARY KEY,
                    template_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    category TEXT DEFAULT '',
                    content TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{{}}',
                    updated_at TEXT NOT NULL
                );
                """
            )

    def list_tables(self) -> list[str]:
        with self._connect() as conn:
            if self.is_postgres:
                rows = conn.execute(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
                ).fetchall()
                return [r["tablename"] for r in rows]
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
            return [r["name"] for r in rows]

    def upsert_source(self, src: dict[str, Any]) -> None:
        now = utc_now_iso()
        enabled_val = bool(src.get("enabled", True)) if self.is_postgres else (1 if src.get("enabled", True) else 0)
        with self._connect() as conn:
            conn.execute(
                self._p(
                    """
                    INSERT INTO sources (
                        source_id, name, track, url, category, visibility, tier, interval_minutes, enabled, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(source_id) DO UPDATE SET
                        name = excluded.name,
                        track = excluded.track,
                        url = excluded.url,
                        category = excluded.category,
                        visibility = excluded.visibility,
                        tier = excluded.tier,
                        interval_minutes = excluded.interval_minutes,
                        enabled = excluded.enabled,
                        updated_at = excluded.updated_at
                    """
                ),
                (
                    src["source_id"],
                    src.get("name", src["source_id"]),
                    src.get("track", "web_catalog"),
                    src.get("url", ""),
                    src.get("category", ""),
                    src.get("visibility", "public"),
                    int(src.get("tier", 2)),
                    int(src.get("interval_minutes", 120)),
                    enabled_val,
                    now,
                ),
            )

    def upsert_template(
        self,
        template_id: str,
        template_type: str,
        title: str,
        category: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)
        with self._connect() as conn:
            conn.execute(
                self._p(
                    """
                    INSERT INTO templates (
                        template_id, template_type, title, category, content, metadata_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(template_id) DO UPDATE SET
                        template_type = excluded.template_type,
                        title = excluded.title,
                        category = excluded.category,
                        content = excluded.content,
                        metadata_json = excluded.metadata_json,
                        updated_at = excluded.updated_at
                    """
                ),
                (template_id, template_type, title, category, content, meta_json, now),
            )

    def upsert_inventory_item(self, item: dict[str, Any]) -> None:
        now = utc_now_iso()
        asking = item.get("asking_price")
        floor = item.get("floor_price")
        status = item.get("status") or ("ready" if asking is not None else "pending_pricing")
        with self._connect() as conn:
            conn.execute(
                self._p(
                    """
                    INSERT INTO inventory (
                        sku, name, category, brand, model, voltage, dimensions,
                        condition_note, asking_price, floor_price, status,
                        photo_status, drive_folder_id, drive_file_id, drive_view_url,
                        warehouse_location, internal_notes, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sku) DO UPDATE SET
                        name = excluded.name,
                        category = excluded.category,
                        brand = excluded.brand,
                        model = excluded.model,
                        voltage = excluded.voltage,
                        dimensions = excluded.dimensions,
                        condition_note = excluded.condition_note,
                        asking_price = COALESCE(excluded.asking_price, inventory.asking_price),
                        floor_price = COALESCE(excluded.floor_price, inventory.floor_price),
                        status = excluded.status,
                        photo_status = excluded.photo_status,
                        drive_folder_id = excluded.drive_folder_id,
                        drive_file_id = CASE WHEN excluded.drive_file_id != '' THEN excluded.drive_file_id ELSE inventory.drive_file_id END,
                        drive_view_url = CASE WHEN excluded.drive_view_url != '' THEN excluded.drive_view_url ELSE inventory.drive_view_url END,
                        warehouse_location = excluded.warehouse_location,
                        internal_notes = excluded.internal_notes,
                        updated_at = excluded.updated_at
                    """
                ),
                (
                    item["sku"],
                    item["name"],
                    item.get("category", "其他生財器具"),
                    item.get("brand") or "待確認",
                    item.get("model") or "待確認",
                    item.get("voltage") or "待確認",
                    item.get("dimensions") or "待確認",
                    item.get("condition_note") or "",
                    asking,
                    floor,
                    status,
                    item.get("photo_status") or "pending_drive_sync",
                    DRIVE_CATALOG_FOLDER_ID,  # 強制鎖定唯一 Drive 圖庫資料夾
                    item.get("drive_file_id") or "",
                    item.get("drive_view_url") or "",
                    item.get("warehouse_location") or "宜蘭倉庫",
                    item.get("internal_notes") or "",
                    now,
                ),
            )

    def update_inventory_pricing(
        self,
        sku: str,
        asking_price: int,
        floor_price: int | None = None,
        status: str = "ready",
        internal_notes: str | None = None,
    ) -> dict[str, Any] | None:
        """庫存補價專用：補齊公開售價與可選內部底價。"""
        if floor_price is not None and floor_price > asking_price:
            raise ValueError("floor_price cannot exceed asking_price.")
        now = utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(self._p("SELECT * FROM inventory WHERE sku = ?"), (sku,)).fetchone()
            if not row:
                return None
            new_floor = floor_price if floor_price is not None else row["floor_price"]
            new_notes = internal_notes if internal_notes is not None else row["internal_notes"]
            conn.execute(
                self._p(
                    """
                    UPDATE inventory
                    SET asking_price = ?, floor_price = ?, status = ?, internal_notes = ?, updated_at = ?
                    WHERE sku = ?
                    """
                ),
                (asking_price, new_floor, status, new_notes, now, sku),
            )
            updated = conn.execute(self._p("SELECT * FROM inventory WHERE sku = ?"), (sku,)).fetchone()
            return dict(updated) if updated else None

    def list_public_catalog(self) -> list[dict[str, Any]]:
        """對外公開型錄查詢：嚴格從 public_inventory_catalog 視圖讀取，絕無底價欄位。"""
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM public_inventory_catalog ORDER BY updated_at DESC").fetchall()
            return [dict(r) for r in rows]

    def list_internal_inventory(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if status:
                rows = conn.execute(
                    self._p("SELECT * FROM inventory WHERE status = ? ORDER BY updated_at DESC"),
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM inventory ORDER BY updated_at DESC").fetchall()
            return [dict(r) for r in rows]

    def insert_price_history(self, record: dict[str, Any]) -> bool:
        now = record.get("observed_at") or utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                self._p(
                    """
                    INSERT INTO price_history (
                        external_id, source_platform, title, category, brand, model,
                        price, region, condition_note, listing_url, observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(external_id) DO NOTHING
                    """
                ),
                (
                    record["external_id"],
                    record.get("source_platform", "fb_marketplace"),
                    record["title"],
                    record.get("category") or "未分類",
                    record.get("brand") or "待確認",
                    record.get("model") or "待確認",
                    int(record["price"]),
                    record.get("region") or "",
                    record.get("condition_note") or "",
                    record.get("listing_url") or "",
                    now,
                ),
            )
            return cur.rowcount > 0

    def upsert_buyer_with_need(self, buyer: dict[str, Any], need: dict[str, Any] | None = None) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._p(
                    """
                    INSERT INTO buyers (
                        buyer_id, name, contact_channel, contact_handle, region, business_type, notes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(buyer_id) DO UPDATE SET
                        name = excluded.name,
                        contact_channel = excluded.contact_channel,
                        contact_handle = excluded.contact_handle,
                        region = excluded.region,
                        business_type = excluded.business_type,
                        notes = excluded.notes
                    """
                ),
                (
                    buyer["buyer_id"],
                    buyer["name"],
                    buyer.get("contact_channel", "LINE"),
                    buyer.get("contact_handle", ""),
                    buyer.get("region", ""),
                    buyer.get("business_type", ""),
                    buyer.get("notes", ""),
                    now,
                ),
            )
            if need:
                conn.execute(
                    self._p(
                        """
                        INSERT INTO buyer_needs (
                            buyer_id, category, keywords, max_budget, preferred_region, urgency, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """
                    ),
                    (
                        buyer["buyer_id"],
                        need.get("category", "其他生財器具"),
                        need["keywords"],
                        need.get("max_budget"),
                        need.get("preferred_region", ""),
                        need.get("urgency", "normal"),
                        need.get("status", "active"),
                        now,
                    ),
                )

    def upsert_lead(self, lead: dict[str, Any]) -> None:
        now = utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                self._p(
                    """
                    INSERT INTO leads (
                        lead_id, title, region, address_hint, source_url,
                        signal_type, estimated_items, status, notes, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(lead_id) DO UPDATE SET
                        title = excluded.title,
                        region = excluded.region,
                        address_hint = excluded.address_hint,
                        source_url = excluded.source_url,
                        signal_type = excluded.signal_type,
                        estimated_items = excluded.estimated_items,
                        status = excluded.status,
                        notes = excluded.notes
                    """
                ),
                (
                    lead["lead_id"],
                    lead["title"],
                    lead.get("region", ""),
                    lead.get("address_hint", ""),
                    lead.get("source_url", ""),
                    lead.get("signal_type", "closure"),
                    lead.get("estimated_items", ""),
                    lead.get("status", "new"),
                    lead.get("notes", ""),
                    now,
                ),
            )

    def get_reconciliation_summary(self) -> dict[str, Any]:
        """第 2 條驗收對賬報表：統計所有資料表真實筆數與待補價／待同步圖檔數量。"""
        with self._connect() as conn:
            counts: dict[str, int] = {}
            for tbl in (
                "sources",
                "listings",
                "listing_analysis",
                "inventory",
                "buyers",
                "buyer_needs",
                "leads",
                "price_history",
                "alerts",
                "templates",
            ):
                row = conn.execute(f"SELECT COUNT(*) AS cnt FROM {tbl}").fetchone()
                counts[tbl] = int(row["cnt"] if isinstance(row, dict) or hasattr(row, "keys") else row[0])

            pending_pricing = conn.execute(
                "SELECT COUNT(*) AS cnt FROM inventory WHERE asking_price IS NULL OR status = 'pending_pricing'"
            ).fetchone()
            pending_photos = conn.execute(
                "SELECT COUNT(*) AS cnt FROM inventory WHERE photo_status = 'pending_drive_sync'"
            ).fetchone()
            public_ready = conn.execute("SELECT COUNT(*) AS cnt FROM public_inventory_catalog").fetchone()

        return {
            "generated_at": utc_now_iso(),
            "drive_catalog_folder_id": DRIVE_CATALOG_FOLDER_ID,
            "table_counts": counts,
            "inventory_pending_pricing": int(pending_pricing["cnt"]),
            "inventory_pending_drive_photo": int(pending_photos["cnt"]),
            "public_catalog_ready": int(public_ready["cnt"]),
        }
